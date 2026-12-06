import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AppConfig
from .name_templates import render_template
from .state import append_job_log


class NamingError(RuntimeError):
    pass


INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*]')


def select_likely_movie_feature_rows(rip_rows) -> list[Any]:
    if not rip_rows:
        return []

    rows_with_duration = [
        row for row in rip_rows
        if row["duration_seconds"] is not None and float(row["duration_seconds"]) > 0
    ]
    if not rows_with_duration:
        return list(rip_rows)

    feature_rows = [
        row for row in rows_with_duration
        if float(row["duration_seconds"]) >= 45 * 60
    ]
    if feature_rows:
        return feature_rows

    sorted_rows = sorted(
        rows_with_duration,
        key=lambda row: float(row["duration_seconds"] or 0.0),
        reverse=True,
    )
    longest = float(sorted_rows[0]["duration_seconds"] or 0.0)
    second_longest = float(sorted_rows[1]["duration_seconds"] or 0.0) if len(sorted_rows) > 1 else 0.0

    # Allow short features when one title clearly dominates the rest,
    # while still blocking collections of similarly short extras.
    dominance_floor = max(longest * 0.90, second_longest * 1.40 if second_longest > 0 else 0.0, 30 * 60)
    dominant_rows = [
        row for row in sorted_rows
        if float(row["duration_seconds"] or 0.0) >= dominance_floor
    ]
    return dominant_rows


def finalize_job_outputs(conn, cfg: AppConfig, job_id: str) -> dict[str, Any]:
    job = conn.execute(
        """
        SELECT media_type, movie_mode
        FROM jobs
        WHERE id = ?
        """,
        (job_id,),
    ).fetchone()
    if not job:
        raise NamingError("Job not found for finalization.")

    sel = conn.execute(
        """
        SELECT media_type, tmdb_id, title, year, season_number
        FROM job_selected_media
        WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    if not sel:
        if str(job["media_type"] or "tv") == "movie" and str(job["movie_mode"] or "single") != "single":
            sel = None
        else:
            raise NamingError("No selected media metadata found for naming.")

    media_type = str(job["media_type"] or (sel["media_type"] if sel else "tv"))
    movie_mode = str(job["movie_mode"] or "single")
    base_title = _sanitize_name(str(sel["title"])) if sel else ""
    year = sel["year"] if sel else None
    title_year = f"{base_title} ({year})" if year else base_title

    finalize_root = Path(cfg.staging_root) / "jobs" / job_id / "finalized"
    finalize_root.mkdir(parents=True, exist_ok=True)

    conn.execute("DELETE FROM outputs WHERE job_id = ?", (job_id,))

    if media_type == "movie" and movie_mode != "single":
        manifest_items = _finalize_multi_movie(conn, cfg, job_id, finalize_root)
    elif media_type == "movie":
        source = _pick_movie_source(conn, job_id)
        if not source:
            raise NamingError("No source file found for movie finalization.")
        target_path = finalize_root / movie_relative_path(cfg, base_title, year)
        written, status, reason = _place_file(source, target_path, cfg.collision_policy)
        out_row = _insert_output(conn, job_id, written, status=status, last_error=reason)
        manifest_items = [{
            "output_id": out_row,
            "source_file": str(source),
            "local_path": str(written),
            "status": status,
            "reason": reason,
        }]
    else:
        manifest_items = _finalize_tv(
            conn, cfg, job_id, finalize_root, title_year, sel["season_number"], show=base_title, year=year
        )

    manifest = {
        "job_id": job_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "items": manifest_items,
    }
    conn.execute(
        "INSERT INTO finalized_manifests (job_id, manifest_json, created_at) VALUES (?, ?, ?)",
        (job_id, json.dumps(manifest, ensure_ascii=True), manifest["created_at"]),
    )
    append_job_log(conn, job_id, "INFO", f"Finalization complete. Items={len(manifest_items)}", None, None)
    conn.commit()
    return manifest


def movie_relative_path(cfg: AppConfig, title: str, year: Any) -> Path:
    """Where a film goes under the films folder, per movie_name_template. Title must be sanitized."""
    values = {"title": title, "year": year, "title_year": f"{title} ({year})" if year else title}
    return _with_mkv(render_template(cfg.movie_name_template, values))


def _tv_relative_path(
    cfg: AppConfig, title_year: str, show: str, year: Any, season_no: int, eps: list[int], episode_title: str
) -> Path:
    code = f"s{season_no:02d}e{eps[0]:02d}" + (f"-e{eps[-1]:02d}" if len(eps) > 1 else "")
    values = {
        "show": show, "year": year, "show_year": title_year, "season": season_no,
        "episode": eps[0], "episode_end": eps[-1], "episode_code": code, "episode_title": episode_title,
    }
    return _with_mkv(render_template(cfg.tv_name_template, values))


def _with_mkv(relative: Path) -> Path:
    # Appended, not with_suffix: a title such as "Say Little Hen ..." ends in
    # dots that with_suffix would take for an extension.
    return relative.with_name(relative.name + ".mkv")


def _finalize_multi_movie(conn, cfg: AppConfig, job_id: str, finalize_root: Path) -> list[dict[str, Any]]:
    slots = conn.execute(
        """
        SELECT slot_index, tmdb_id, title, year, rip_title_id
        FROM job_selected_movies
        WHERE job_id = ?
        ORDER BY slot_index ASC
        """,
        (job_id,),
    ).fetchall()
    if not slots:
        raise NamingError("No selected movie slots found for movie-pack finalization.")

    assigned = _assign_movie_slots(conn, job_id, slots)
    items: list[dict[str, Any]] = []
    for slot in assigned:
        source = _pick_movie_source_by_rip_title(conn, int(slot["rip_title_id"]))
        if not source:
            raise NamingError(f"No source file found for movie slot {int(slot['slot_index'])}.")
        base_title = _sanitize_name(str(slot["title"]))
        year = slot["year"]
        target_path = finalize_root / movie_relative_path(cfg, base_title, year)
        written, status, reason = _place_file(source, target_path, cfg.collision_policy)
        out_row = _insert_output(conn, job_id, written, status=status, last_error=reason)
        items.append(
            {
                "output_id": out_row,
                "slot_index": int(slot["slot_index"]),
                "tmdb_id": int(slot["tmdb_id"]),
                "source_file": str(source),
                "local_path": str(written),
                "status": status,
                "reason": reason,
            }
        )
    return items


def _finalize_tv(
    conn, cfg: AppConfig, job_id: str, finalize_root: Path, title_year: str, season_number,
    *, show: str = "", year: Any = None,
) -> list[dict[str, Any]]:
    default_season = int(season_number or 1)

    mappings = conn.execute(
        """
        SELECT em.id, em.season_number, em.episode_start, em.episode_end, em.tmdb_episode_ids_json,
               em.episode_titles_json, em.needs_split,
               rt.source_file
        FROM episode_mappings em
        LEFT JOIN rip_titles rt ON rt.id = em.rip_title_id
        WHERE em.job_id = ? AND em.episode_start IS NOT NULL
        ORDER BY em.episode_start ASC
        """,
        (job_id,),
    ).fetchall()

    items: list[dict[str, Any]] = []
    for m in mappings:
        # Each mapping carries its own season. On an ordinary disc they all
        # match the job's, but a compilation draws from across the show, and
        # using one season for the whole job would file "Minnie's Picnic"
        # (S02E05) as s01e05 in the Season 01 folder -- wrong name, wrong
        # place, and nothing downstream would notice.
        # Explicit None check, not `or`: specials are season 0, which is falsy,
        # so `or default_season` filed every special under the job's season.
        season_no = (
            int(m["season_number"]) if m["season_number"] is not None else default_season
        )
        eps = list(range(int(m["episode_start"]), int(m["episode_end"]) + 1))
        if not eps:
            # An inverted range resolves to no episodes at all. Naming a file
            # after nothing is not recoverable here, and skipping it would
            # quietly leave an episode off the NAS -- so stop with a message
            # that says which row to fix instead of an IndexError below.
            raise NamingError(
                f"Mapping {m['id']} has an inverted episode range "
                f"E{m['episode_start']}..E{m['episode_end']}; fix that row in the review and resume."
            )
        titles_json = json.loads(m["episode_titles_json"] or "[]")
        ep_titles = [
            str(titles_json[i]) if i < len(titles_json) and titles_json[i] else f"Episode {ep}"
            for i, ep in enumerate(eps)
        ]
        split_rows = conn.execute(
            """
            SELECT output_file, segment_index
            FROM split_plans
            WHERE mapping_id = ? AND status = 'done'
            ORDER BY segment_index ASC
            """,
            (int(m["id"]),),
        ).fetchall()

        if split_rows:
            for idx, split_row in enumerate(split_rows):
                source = Path(str(split_row["output_file"]))
                if not source.exists():
                    continue
                ep_num = eps[idx] if idx < len(eps) else eps[-1]
                ep_title = ep_titles[idx] if idx < len(ep_titles) else ep_titles[-1]
                target_path = finalize_root / _tv_relative_path(
                    cfg, title_year, show, year, season_no, [ep_num], _sanitize_name(ep_title)
                )
                written, status, reason = _place_file(source, target_path, cfg.collision_policy)
                out_row = _insert_output(conn, job_id, written, status=status, last_error=reason)
                items.append(
                    {
                        "output_id": out_row,
                        "mapping_id": int(m["id"]),
                        "source_file": str(source),
                        "local_path": str(written),
                        "status": status,
                        "reason": reason,
                    }
                )
        else:
            source = _pick_source_for_mapping(conn, int(m["id"]), str(m["source_file"] or ""))
            if not source:
                continue
            title_suffix = " & ".join(_sanitize_name(t) for t in ep_titles if t) or f"Episode {eps[0]}"
            target_path = finalize_root / _tv_relative_path(
                cfg, title_year, show, year, season_no, eps, title_suffix
            )
            written, status, reason = _place_file(source, target_path, cfg.collision_policy)
            out_row = _insert_output(conn, job_id, written, status=status, last_error=reason)
            items.append(
                {
                    "output_id": out_row,
                    "mapping_id": int(m["id"]),
                    "source_file": str(source),
                    "local_path": str(written),
                    "status": status,
                    "reason": reason,
                }
            )
    return items


def _pick_source_for_mapping(conn, mapping_id: int, default_source: str) -> Path | None:
    split = conn.execute(
        """
        SELECT output_file
        FROM split_plans
        WHERE mapping_id = ? AND status = 'done'
        ORDER BY segment_index ASC
        LIMIT 1
        """,
        (mapping_id,),
    ).fetchone()
    if split and split["output_file"]:
        p = Path(str(split["output_file"]))
        if p.exists():
            return p
    if default_source:
        p = Path(default_source)
        if p.exists():
            return p
    return None


def _pick_movie_source(conn, job_id: str) -> Path | None:
    split_row = conn.execute(
        """
        SELECT output_file AS p
        FROM split_plans
        WHERE job_id = ? AND status = 'done'
        ORDER BY end_seconds - start_seconds DESC, id ASC
        LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if split_row and split_row["p"]:
        path = Path(str(split_row["p"]))
        if path.exists():
            return path

    rip_rows = conn.execute(
        """
        SELECT source_file, duration_seconds
        FROM rip_titles
        WHERE job_id = ?
        ORDER BY duration_seconds DESC, title_id ASC, id ASC
        """,
        (job_id,),
    ).fetchall()
    if not rip_rows:
        return None

    main_rows = select_likely_movie_feature_rows(rip_rows)
    if not main_rows and len(rip_rows) > 1:
        return None
    candidate_rows = main_rows or rip_rows
    for row in candidate_rows:
        path = Path(str(row["source_file"]))
        if path.exists():
            return path
    return None


def _pick_movie_source_by_rip_title(conn, rip_title_id: int) -> Path | None:
    row = conn.execute(
        """
        SELECT source_file AS p
        FROM rip_titles
        WHERE id = ?
        """,
        (rip_title_id,),
    ).fetchone()
    if not row:
        return None
    path = Path(str(row["p"]))
    return path if path.exists() else None


def plan_movie_slot_sources(
    rip_rows,
    slot_indices: list[int],
    chosen: dict[int, int | None],
) -> dict[int, int]:
    """Decide which rip title becomes each movie slot of a multi-movie disc.

    `rip_rows` must be ordered by MakeMKV title number. A slot keeps the rip
    title the user chose for it; every other slot takes the next feature title
    in disc order that no slot has claimed. Claimed titles are skipped so two
    slots can never share a file -- a plain positional zip handed slot 1's
    explicit choice to slot 2 as well whenever slot 1 picked the second title.
    Slots that cannot be filled are left out of the result.
    """
    valid_ids = {int(row["id"]) for row in rip_rows}
    main_rows = select_likely_movie_feature_rows(rip_rows)
    source_rows = main_rows if len(main_rows) >= len(slot_indices) else list(rip_rows)

    plan: dict[int, int] = {}
    for slot_index in slot_indices:
        explicit = chosen.get(slot_index)
        if explicit is not None and int(explicit) in valid_ids and int(explicit) not in plan.values():
            plan[slot_index] = int(explicit)
    for slot_index in slot_indices:
        if slot_index in plan:
            continue
        free = next((int(row["id"]) for row in source_rows if int(row["id"]) not in plan.values()), None)
        if free is not None:
            plan[slot_index] = free
    return plan


def fetch_movie_rip_rows(conn, job_id: str) -> list[Any]:
    return conn.execute(
        """
        SELECT id, title_id, duration_seconds
        FROM rip_titles
        WHERE job_id = ?
        ORDER BY title_id ASC, id ASC
        """,
        (job_id,),
    ).fetchall()


def _assign_movie_slots(conn, job_id: str, slots) -> list[dict[str, Any]]:
    rip_rows = fetch_movie_rip_rows(conn, job_id)
    if not rip_rows:
        raise NamingError("No rip titles found for movie-pack finalization.")

    slot_indices = [int(slot["slot_index"]) for slot in slots]
    plan = plan_movie_slot_sources(
        rip_rows,
        slot_indices,
        {int(slot["slot_index"]): slot["rip_title_id"] for slot in slots},
    )
    if len(plan) < len(slot_indices):
        raise NamingError("Not enough rip titles found to assign selected movie slots.")

    assigned: list[dict[str, Any]] = []
    for slot in slots:
        rip_title_id = plan[int(slot["slot_index"])]
        conn.execute(
            """
            UPDATE job_selected_movies
            SET rip_title_id = ?, updated_at = ?
            WHERE job_id = ? AND slot_index = ?
            """,
            (rip_title_id, datetime.now(timezone.utc).isoformat(), job_id, int(slot["slot_index"])),
        )
        assigned.append(
            {
                **dict(slot),
                "rip_title_id": rip_title_id,
            }
        )
    conn.commit()
    return assigned


def _insert_output(conn, job_id: str, local_path: Path, status: str, last_error: str | None) -> int:
    cur = conn.execute(
        """
        INSERT INTO outputs (job_id, local_path, transfer_status, last_error)
        VALUES (?, ?, ?, ?)
        """,
        (job_id, str(local_path), "pending" if status == "ok" else "error", last_error),
    )
    return int(cur.lastrowid)


def _place_file(source: Path, target: Path, collision_policy: str) -> tuple[Path, str, str | None]:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if collision_policy == "overwrite":
            target.unlink()
        else:
            return target, "skipped", "collision_skip"
    shutil.copy2(source, target)
    return target, "ok", None


def _sanitize_name(value: str) -> str:
    v = INVALID_PATH_CHARS.sub("", value).strip()
    v = re.sub(r"\s+", " ", v)
    return v[:180] if len(v) > 180 else v
