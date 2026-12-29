import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from autorippr.config import ConfigError, load_config
from autorippr.db import open_db
from autorippr.logger import configure_logging, get_logger
from autorippr.notify import EVENT_TEST, send_notification
from autorippr.state import (
    set_awaiting_review,
    InvalidTransitionError,
    create_job,
    get_job,
    list_job_logs,
    list_jobs,
    transition_job,
    update_job_disc_profile,
)
from autorippr.rip import (
    RipError,
    choose_title_version,
    describe_title_versions,
    discover_optical_drives,
    execute_rip_job,
    get_makemkv_status,
)
from autorippr.tmdb import (
    TmdbError,
    UNSURE_BEFORE_RIP_PREFIX,
    fetch_tmdb_tv_episodes,
    fetch_tv_show_seasons,
    identify_job_with_tmdb,
    search_job_with_tmdb_query,
    preselect_tv_show,
    search_tv_shows,
    select_tmdb_candidate,
    suggest_episode_range,
)
from autorippr.mapper import (
    MappingError,
    analyze_dvd_menu,
    fetch_compilation_episodes,
    map_job_episodes,
    set_mapping_ignore,
    set_mapping_override,
    set_mapping_source_override,
)
from autorippr.splitter import SplitError, execute_splits, plan_splits_for_job, set_manual_split_timestamps
from autorippr.naming import (
    NamingError,
    fetch_movie_rip_rows,
    finalize_job_outputs,
    plan_movie_slot_sources,
    select_likely_movie_feature_rows,
)
from autorippr.transfer import TransferError, transfer_job_outputs
from autorippr.pipeline import resume_incomplete_jobs, run_pipeline_for_job
from autorippr.progress import get_progress
from autorippr.job_ops import (
    JobDeleteError,
    local_artifact_bytes,
    reclaim_completed_jobs,
    summarize_reclaimable,
    cancel_job,
    clear_job_local_artifacts,
    clear_job_output_artifacts,
    delete_job,
    remap_job_remote_output,
)


# Columns SQLite stores as INTEGER but that mean true/false. The Rust layer
# deserializes job rows into typed structs, so a raw 0 lands as
# "invalid type: integer `0`, expected a boolean" and the whole job list fails
# to parse -- the UI goes blank with no jobs. Normalize on the way out.
JOB_BOOLEAN_COLUMNS = ("awaiting_review",)


def _normalize_job_row(job: dict[str, Any]) -> dict[str, Any]:
    """Give a job row JSON types the typed consumers expect."""
    normalized = dict(job)
    for column in JOB_BOOLEAN_COLUMNS:
        if column in normalized:
            normalized[column] = bool(normalized[column])
    return normalized


def _load_json_file(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_text_file(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _job_has_local_artifacts(staging_root: str, job_id: str) -> bool:
    job_dir = Path(staging_root) / "jobs" / job_id
    artifact_dirs = [
        job_dir / "rip_output",
        job_dir / "split_output",
        job_dir / "finalized",
        job_dir / "menu_analysis",
        job_dir / "dvdnav_menu",
        job_dir / "dvd_arch_menu",
        job_dir / "ocr",
    ]
    return any(path.exists() for path in artifact_dirs)


# How long a stage may report without advancing before the UI flags it for
# review. Long enough to survive MakeMKV retrying a scratched sector, short
# enough that a genuinely wedged rip does not burn an evening.
STALL_WARN_SECONDS = 60.0
# The rip loop writes a progress heartbeat every second, so a row that has not
# been touched in three minutes means the process writing it is gone -- not
# that the disc is slow.
ABANDONED_RIP_SECONDS = 180.0
# Before MakeMKV starts saving it analyses the disc ("Processing title sets"),
# and on a slow drive that phase sat still for minutes on a healthy rip -- long
# enough for the one-minute warning to fire and invite a Resume.
STALL_WARN_BEFORE_SAVING_SECONDS = 300.0


def _seconds_since_heartbeat(progress_row: dict[str, Any] | None) -> float | None:
    """
    Seconds since anything wrote to the progress row at all, by wall clock.

    This is the check that catches a dead writer. Comparing the row against
    itself cannot: when the process writing it dies, updated_at and
    last_advance_at freeze at the same instant, so the difference stays zero
    and the job reads as perfectly healthy forever.
    """
    if not progress_row:
        return None
    updated = _parse_iso_timestamp(progress_row.get("updated_at"))
    if updated is None:
        return None
    return max(0.0, (datetime.now(timezone.utc) - updated).total_seconds())


def _stall_warn_seconds(progress_row: dict[str, Any] | None) -> float:
    """How long progress may sit still before it counts as stalled."""
    detail = str((progress_row or {}).get("detail") or "")
    if detail and not detail.startswith("Saving"):
        return STALL_WARN_BEFORE_SAVING_SECONDS
    return STALL_WARN_SECONDS


def _seconds_since_last_advance(progress_row: dict[str, Any] | None) -> float | None:
    """Seconds since progress last actually moved, or None if unknown."""
    if not progress_row:
        return None
    last_advance = _parse_iso_timestamp(progress_row.get("last_advance_at"))
    updated = _parse_iso_timestamp(progress_row.get("updated_at"))
    if last_advance is None or updated is None:
        return None
    # Compare against the row's own latest heartbeat rather than wall-clock
    # now: if the writing process died the row goes stale, and that is a
    # different failure that the job's updated_at check already covers.
    return max(0.0, (updated - last_advance).total_seconds())


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _build_progress_state(
    cfg,
    job: dict[str, Any],
    progress_row: dict[str, Any] | None,
    output_rows: list[Any],
    job_id: str,
) -> dict[str, Any]:
    """
    Build the progress block the UI renders, from the structured job_progress
    row that the pipeline stages write.

    Overall fraction is a blend: which stage the job is in sets the coarse
    position, and the active stage's own fraction fills in between. Ripping and
    copying dominate the wall clock, so they get most of the bar.
    """
    status = str(job.get("status") or "queued")
    media_type = str(job.get("media_type") or "movie")
    movie_stages = ["queued", "ripping", "identifying", "renaming", "copying", "done"]
    tv_stages = ["queued", "ripping", "identifying", "mapping", "splitting", "renaming", "copying", "done"]
    stage_order = movie_stages if media_type == "movie" else tv_stages
    current_index = stage_order.index(status) if status in stage_order else 0
    overall_fraction = current_index / max(1, (len(stage_order) - 1))
    progress = {
        "overall_fraction": overall_fraction,
        "stage_fraction": 0.0,
        "detail": None,
        "eta_seconds": None,
        "rate_mb_s": None,
        "current_mb": None,
        "total_mb": None,
        "kind": None,
        "title_index": None,
        "title_count": None,
    }

    row = progress_row if progress_row and str(progress_row.get("stage")) == status else None

    if status == "ripping":
        stage_fraction = _progress_fraction(row)
        current_mb = _progress_float(row, "current_units")
        total_mb = _progress_float(row, "total_units")
        if stage_fraction is None:
            # A rip that has started but not yet reported a measurable total:
            # show indeterminate-ish motion rather than a bar pinned at zero.
            stage_fraction = 0.0 if current_mb is None else 0.5
        progress.update(
            {
                "overall_fraction": 0.10 + (0.45 if media_type == "movie" else 0.35) * stage_fraction,
                "stage_fraction": stage_fraction,
                "detail": (row or {}).get("detail") or "Ripping in progress",
                "eta_seconds": _progress_float(row, "eta_seconds"),
                "rate_mb_s": _progress_float(row, "rate_per_second"),
                "current_mb": current_mb,
                "total_mb": total_mb,
                "kind": "ripping",
                "title_index": (row or {}).get("title_index"),
                "title_count": (row or {}).get("title_count"),
            }
        )
        return progress

    if status == "copying":
        # The progress row tracks the file being copied right now; the UI wants
        # the whole job, so aggregate across outputs from disk and take only
        # rate/ETA from the row.
        total_bytes = 0
        copied_bytes = 0
        finalize_root = Path(cfg.staging_root) / "jobs" / job_id / "finalized"
        for output_row in output_rows:
            local_path = Path(str(output_row["local_path"]))
            if not local_path.exists():
                continue
            size = local_path.stat().st_size
            total_bytes += size
            if output_row["transfer_status"] == "done" and output_row["nas_path"]:
                copied_bytes += size
                continue
            try:
                relative = local_path.relative_to(finalize_root)
                base = "Movies" if media_type == "movie" else "TVShows"
                temp_dest = Path(cfg.nas_root) / base / relative
                temp_path = temp_dest.with_suffix(temp_dest.suffix + ".part")
                if temp_path.exists():
                    copied_bytes += temp_path.stat().st_size
            except (ValueError, OSError):
                pass
        total_mb = total_bytes / (1024 * 1024) if total_bytes else None
        current_mb = copied_bytes / (1024 * 1024) if total_bytes else None
        stage_fraction = min(0.99, copied_bytes / total_bytes) if total_bytes else 0.0
        progress.update(
            {
                "overall_fraction": (0.85 if media_type == "movie" else 0.92) + (0.15 if media_type == "movie" else 0.08) * stage_fraction,
                "stage_fraction": stage_fraction,
                "detail": f"Copying {current_mb:.1f} / {total_mb:.1f} MB" if current_mb is not None and total_mb else "Copying in progress",
                "eta_seconds": _progress_float(row, "eta_seconds"),
                "rate_mb_s": _progress_float(row, "rate_per_second"),
                "current_mb": current_mb,
                "total_mb": total_mb,
                "kind": "copying",
            }
        )
        return progress

    if status == "done":
        progress["overall_fraction"] = 1.0
        progress["stage_fraction"] = 1.0
        progress["detail"] = "Completed"
        return progress

    # Stages without their own measurable work (identify, map, rename) still
    # surface whatever detail the stage reported.
    if row and row.get("detail"):
        progress["detail"] = row.get("detail")
        progress["kind"] = row.get("kind")

    return progress


def _progress_float(row: dict[str, Any] | None, key: str) -> float | None:
    if not row:
        return None
    value = row.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _progress_fraction(row: dict[str, Any] | None) -> float | None:
    current = _progress_float(row, "current_units")
    total = _progress_float(row, "total_units")
    if current is None or not total or total <= 0:
        return None
    return min(0.99, max(0.0, current / total))


def _build_storage_state(cfg, job_id: str) -> dict[str, Any]:
    """
    Staging space: what this job is holding, and what is left on the drive.

    Staging is the binding constraint when working through a collection -- each
    disc leaves several gigabytes behind -- so the amount a job is occupying
    and the room remaining both belong on screen, not just in a file manager.
    """
    state: dict[str, Any] = {
        "job_bytes": 0,
        "free_bytes": None,
        "total_bytes": None,
        "staging_root": cfg.staging_root,
    }
    try:
        state["job_bytes"] = local_artifact_bytes(cfg.staging_root, job_id)
    except OSError:
        pass
    try:
        usage = shutil.disk_usage(cfg.staging_root)
        state["free_bytes"] = int(usage.free)
        state["total_bytes"] = int(usage.total)
    except OSError:
        pass
    return state


def _sync_movie_job_status(job: dict[str, Any], selected_media: Any) -> dict[str, Any]:
    if not job:
        return job
    if str(job.get("media_type") or "tv") != "movie":
        return job
    if str(job.get("status")) == "mapping":
        job = dict(job)
        job["status"] = "renaming"
        job["current_stage"] = "renaming"
    if str(job.get("status")) == "identifying" and selected_media is not None:
        job = dict(job)
        job["status"] = "renaming"
        job["current_stage"] = "renaming"
    return job


def _episode_pools_for_snapshot(
    conn, cfg, job: dict[str, Any], selected_media: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    The episode pools the guided review picks from.

    `season_episodes` is the job's own season narrowed to its disc range;
    `all_season_episodes` is the wider fallback. For a season-shaped disc the
    two differ only by that range. A compilation has no season of its own --
    its episodes come from across the show -- so it gets the whole run, each
    episode carrying the season it belongs to, and an empty scoped pool.
    """
    season_episodes: list[dict[str, Any]] = []
    all_season_episodes: list[dict[str, Any]] = []
    if not selected_media or str(selected_media["media_type"]) != "tv":
        return season_episodes, all_season_episodes

    if str(job.get("disc_scope") or "") == "compilation":
        all_season_episodes = fetch_compilation_episodes(
            conn,
            cfg,
            int(selected_media["tmdb_id"]),
            include_specials=bool(job.get("include_specials")),
        )
        return season_episodes, all_season_episodes

    job_season = job.get("season_number")
    selected_season = selected_media["season_number"]
    season_number = int(job_season or selected_season or 1)
    all_season_episodes = [
        {**dict(ep), "season_number": season_number}
        for ep in fetch_tmdb_tv_episodes(conn, cfg, int(selected_media["tmdb_id"]), season_number)
    ]
    season_episodes = list(all_season_episodes)
    if job.get("episode_range_start") is not None and job.get("episode_range_end") is not None:
        start = int(job["episode_range_start"])
        end = int(job["episode_range_end"])
        season_episodes = [
            ep for ep in season_episodes
            if start <= int(ep["episode_number"]) <= end
        ]
    return season_episodes, all_season_episodes


# "single_episode" is a disc holding exactly one episode the user names when
# starting the job, so mapping needs no guessing and no review.
DISC_SCOPES = ["full_season", "partial_season", "single_episode", "special", "custom", "compilation"]


def _movie_slot_sources(conn, job: dict[str, Any], selected_movies) -> list[dict[str, int]]:
    """Which rip title each movie slot will be named from, chosen or not.

    Finalization assigns files with the same planner, so this is exactly what
    will be written -- the UI shows it next to each slot instead of leaving the
    user to guess from the rip-titles table, whose order is not slot order.
    """
    movie_mode = str(job.get("movie_mode") or "single")
    if str(job.get("media_type") or "") != "movie" or movie_mode == "single":
        return []
    required = 3 if movie_mode == "trilogy" else 2
    plan = plan_movie_slot_sources(
        fetch_movie_rip_rows(conn, str(job["id"])),
        list(range(1, required + 1)),
        {int(r["slot_index"]): r["rip_title_id"] for r in selected_movies},
    )
    return [
        {"slot_index": slot_index, "rip_title_id": rip_title_id}
        for slot_index, rip_title_id in sorted(plan.items())
    ]


def _build_review_state(
    *,
    cfg,
    job: dict[str, Any],
    logs: list[dict[str, Any]],
    progress_row: dict[str, Any] | None,
    selected_media: Any,
    selected_movies: list[dict[str, Any]],
    tmdb_rows: list[Any],
    mapping_rows: list[Any],
    rip_title_rows: list[Any],
    bundle_association: Any,
    tmdb_threshold: float,
) -> dict[str, Any]:
    top_candidate = dict(tmdb_rows[0]) if tmdb_rows else None
    movie_mode = str(job.get("movie_mode") or "single")
    required_movie_slots = 3 if movie_mode == "trilogy" else 2 if movie_mode == "double_feature" else 1
    multi_movie_mode = str(job.get("media_type") or "tv") == "movie" and movie_mode != "single"
    tmdb_needed = job.get("status") == "identifying" and (
        len(selected_movies) < required_movie_slots if multi_movie_mode else selected_media is None
    )
    # A movie whose label TMDB could not place is asked about as the rip
    # starts. The job is not blocked -- it is ripping -- so this is flagged
    # separately and the UI offers the choice without showing the job as stuck.
    tmdb_early = (
        job.get("status") == "ripping"
        and str(job.get("media_type") or "tv") == "movie"
        and not multi_movie_mode
        and selected_media is None
        and any(
            str(entry.get("message") or "").startswith(
                (
                    "TMDB candidates need manual review",
                    "TMDB search returned no candidates",
                    UNSURE_BEFORE_RIP_PREFIX,
                )
            )
            for entry in logs
        )
    )
    tmdb_needed = tmdb_needed or tmdb_early
    tmdb_reason = None
    if tmdb_needed:
        if tmdb_early:
            tmdb_reason = (
                "Not sure yet which movie this is. It is checked again against the length of "
                "the film once the disc has been scanned; or choose it now, and the job will "
                "carry straight on when the rip finishes."
            )
        elif multi_movie_mode:
            tmdb_reason = (
                f"Select movies in order: {len(selected_movies)}/{required_movie_slots} slots filled."
            )
        elif top_candidate:
            tmdb_reason = (
                f"Top TMDB candidate score {float(top_candidate['score']):.2f} "
                f"is below threshold {tmdb_threshold:.2f}."
            )
        else:
            tmdb_reason = "No TMDB media has been selected for this job yet."

    low_confidence = [
        dict(row)
        for row in mapping_rows
        if row["confidence"] is None or float(row["confidence"]) < 0.85
    ]
    bundle_gate = bundle_association.get("confidence_gate") if isinstance(bundle_association, dict) else None
    mapping_needed = bool(low_confidence)
    mapping_reason = None
    if not mapping_needed and isinstance(bundle_gate, dict) and bundle_gate.get("ok") is False:
        mapping_needed = True
        mapping_reason = "Bundle association confidence gate is not satisfied."
    elif low_confidence:
        mapping_reason = (
            f"{len(low_confidence)} mapping(s) are below the 0.85 confidence gate."
        )

    rip_needed = False
    rip_reason = None
    rip_details: list[str] = []
    makemkv_log = _read_text_file(Path(cfg.staging_root) / "jobs" / str(job["id"]) / "logs" / "makemkv.log")
    latest_attempt_log = next(
        (
            log for log in reversed(logs)
            if str(log.get("message") or "").startswith("Starting MakeMKV disc-info scan.")
            or str(log.get("message") or "").startswith("Starting MakeMKV rip")
            or "Removed " in str(log.get("message") or "") and "stale rip output file" in str(log.get("message") or "")
        ),
        None,
    )
    latest_attempt_ts = _parse_iso_timestamp(latest_attempt_log.get("timestamp")) if latest_attempt_log else None
    latest_cleanup_log = next(
        (
            log for log in reversed(logs)
            if "Removed " in str(log.get("message") or "") and "stale rip output file" in str(log.get("message") or "")
        ),
        None,
    )
    latest_cleanup_ts = _parse_iso_timestamp(latest_cleanup_log.get("timestamp")) if latest_cleanup_log else None

    if (
        "already exist. do you want to overwrite" in makemkv_log.lower()
        and latest_cleanup_ts is None
        and (latest_attempt_ts is None or latest_cleanup_ts is None or latest_cleanup_ts < latest_attempt_ts)
    ):
        rip_needed = True
        rip_reason = "MakeMKV is blocked on an overwrite prompt because a stale rip output file already exists."
        rip_details.append("Remove stale rip_output files or auto-clear them before retrying.")
    if "MEDIUM ERROR" in makemkv_log or "UNCORRECTABLE ERROR" in makemkv_log:
        rip_needed = True
        if str(job.get("status")) == "ripping":
            rip_reason = "MakeMKV hit disc read errors and is retrying."
            rip_details.append(
                "The rip is still running; let it finish. If the saved file does not match "
                "the disc, the job stops instead of copying it."
            )
        else:
            rip_reason = "MakeMKV reported a disc read error during rip."
            rip_details.append("MakeMKV log contains MEDIUM ERROR / UNCORRECTABLE ERROR.")
    if str(job.get("media_type") or "tv") == "movie" and rip_title_rows:
        main_rows = select_likely_movie_feature_rows(rip_title_rows)
        if not main_rows and len(rip_title_rows) > 1:
            rip_needed = True
            rip_reason = "Only short extra/trailer titles were ripped; no feature-length movie file was found."
            rip_details.append(
                "Movie job has multiple rip titles, but none are at least 45 minutes long."
            )
    if str(job.get("status")) == "ripping" and not job.get("awaiting_review"):
        # A rip is stalled when MakeMKV keeps reporting but stops advancing.
        # job_progress tracks both separately: updated_at moves on every
        # heartbeat, last_advance_at only when the work actually progressed.
        # Tested before the stall check, because a dead writer looks perfectly
        # healthy to that check: it compares the row against itself, and both
        # of its timestamps freeze together when the process writing them dies.
        abandoned_seconds = _seconds_since_heartbeat(progress_row)
        stall_seconds = _seconds_since_last_advance(progress_row)
        if str((progress_row or {}).get("kind") or "") in ("waiting", "rescue"):
            # Deliberately idle: backing off before retrying a drive that lost
            # the disc. Still beating, so the abandoned check stays live.
            stall_seconds = None
        if abandoned_seconds is not None and abandoned_seconds >= ABANDONED_RIP_SECONDS:
            rip_needed = True
            rip_reason = (
                "The rip was abandoned: the backend process stopped reporting. "
                "MakeMKV may still be running in the background."
            )
            rip_details.append(
                f"No progress heartbeat for {int(abandoned_seconds)}s, "
                "and the rip writes one every second."
            )
        elif stall_seconds is not None and stall_seconds >= _stall_warn_seconds(progress_row):
            rip_needed = True
            rip_reason = "Rip appears stalled: MakeMKV has not made progress for a while."
            rip_details.append(
                f"MakeMKV progress has not advanced for {int(stall_seconds)}s."
            )
        elif progress_row is None:
            start_rip_log = next(
                (log for log in logs if str(log.get("message") or "").startswith("Starting MakeMKV rip")),
                None,
            )
            latest_job_update = _parse_iso_timestamp(str(job.get("updated_at") or ""))
            start_rip_ts = _parse_iso_timestamp(start_rip_log.get("timestamp")) if start_rip_log else None
            if start_rip_ts and latest_job_update:
                quiet_seconds = (latest_job_update - start_rip_ts).total_seconds()
                if quiet_seconds >= STALL_WARN_SECONDS:
                    rip_needed = True
                    rip_reason = "Rip appears stalled: MakeMKV started but reported no progress."
                    rip_details.append(
                        f"No rip progress was recorded for {int(quiet_seconds)}s after rip start."
                    )

    return {
        "rip": {
            "needed": rip_needed,
            "reason": rip_reason,
            "details": rip_details,
            "threshold": 0,
        },
        "tmdb": {
            "needed": tmdb_needed,
            "early": tmdb_early,
            "reason": tmdb_reason,
            "threshold": tmdb_threshold,
            "candidate_count": len(tmdb_rows),
            "top_candidate": top_candidate,
            "required_slots": required_movie_slots if multi_movie_mode else 1,
            "selected_slots": len(selected_movies) if multi_movie_mode else (1 if selected_media else 0),
        },
        "mapping": {
            "needed": mapping_needed,
            "reason": mapping_reason,
            "threshold": 0.85,
            "low_confidence_count": len(low_confidence),
            "low_confidence_mappings": low_confidence,
            "bundle_confidence_gate": bundle_gate,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Auto-Ripper foundation CLI")
    default_config = Path(__file__).parent / "config.local.json"
    if not default_config.exists():
        default_config = Path(__file__).parent / "config.json"
    parser.add_argument(
        "--config",
        default=str(default_config),
        help="Path to config file (default: app\\config.local.json if present, else app\\config.json)",
    )

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("validate-config", help="Validate configuration and exit")
    sub.add_parser("makemkv-status", help="Check MakeMKV beta-key and build readiness")
    sub.add_parser("notify-test", help="Send a test notification to the configured webhook")

    job = sub.add_parser("job", help="Job operations")
    job_sub = job.add_subparsers(dest="job_command")

    create = job_sub.add_parser("create", help="Create test job")
    create.add_argument("--disc-label", default="")
    create.add_argument("--optical-drive", default=None)
    create.add_argument("--media-type", default="tv", choices=["tv", "movie"])
    create.add_argument("--movie-mode", default="single", choices=["single", "double_feature", "trilogy"])
    create.add_argument("--disc-scope", default=None, choices=DISC_SCOPES)
    create.add_argument(
        "--tmdb-show-id",
        type=int,
        default=None,
        help="Pre-select the TV show chosen in the disc card, skipping identification",
    )
    create.add_argument(
        "--include-specials",
        action="store_true",
        help="For a compilation disc, also match against the show's specials",
    )
    create.add_argument("--season-number", type=int, default=None)
    create.add_argument("--episode-range-start", type=int, default=None)
    create.add_argument("--episode-range-end", type=int, default=None)

    profile = job_sub.add_parser("set-profile", help="Update disc scope/season/range")
    profile.add_argument("job_id")
    profile.add_argument("--disc-scope", default=None, choices=DISC_SCOPES)
    profile.add_argument("--include-specials", dest="include_specials", action="store_true", default=None)
    profile.add_argument("--no-include-specials", dest="include_specials", action="store_false")
    profile.add_argument("--movie-mode", default=None, choices=["single", "double_feature", "trilogy"])
    profile.add_argument("--season-number", type=int, default=None)
    profile.add_argument("--episode-range-start", type=int, default=None)
    profile.add_argument("--episode-range-end", type=int, default=None)

    advance = job_sub.add_parser("advance", help="Advance job state")
    advance.add_argument("job_id")
    advance.add_argument(
        "to_status",
        choices=[
            "queued",
            "ripping",
            "identifying",
            "mapping",
            "splitting",
            "renaming",
            "copying",
            "done",
            "error",
        ],
    )
    advance.add_argument("--error-message", default=None)

    show = job_sub.add_parser("show", help="Show job + logs")
    show.add_argument("job_id")

    snapshot = job_sub.add_parser("snapshot", help="Show full job state for frontend use")
    snapshot.add_argument("job_id")

    job_sub.add_parser("list", help="List jobs")
    job_delete = job_sub.add_parser("delete", help="Delete job and its staged artifacts")
    job_delete.add_argument("job_id")
    job_cancel = job_sub.add_parser("cancel", help="Cancel an in-progress job")
    job_cancel.add_argument("job_id")
    job_sub.add_parser("reclaimable", help="Report staged space that completed jobs are holding")
    job_sub.add_parser("reclaim-all", help="Free staged files for every completed job")
    job_clear_local = job_sub.add_parser("clear-local", help="Clear local artifacts while keeping the job")
    job_clear_local.add_argument("job_id")
    job_rebuild_output = job_sub.add_parser("rebuild-output", help="Rebuild local/NAS outputs from current selections")
    job_rebuild_output.add_argument("job_id")
    job_remap_remote = job_sub.add_parser("remap-remote", help="Move an existing NAS output to the current TMDB path")
    job_remap_remote.add_argument("job_id")

    rip = sub.add_parser("rip", help="Rip workflow commands")
    rip_sub = rip.add_subparsers(dest="rip_command")
    rip_choose = rip_sub.add_parser(
        "choose-version", help="Pick which version of the movie to rip when a disc has several"
    )
    rip_choose.add_argument("job_id")
    rip_choose.add_argument("title_id", type=int)

    rip_drives = rip_sub.add_parser("drives", help="List optical drives/disc status")
    rip_drives.set_defaults(_cmd="rip_drives")

    rip_run = rip_sub.add_parser("run", help="Run rip on a job")
    rip_run.add_argument("job_id")
    rip_run.add_argument("--optical-drive", default=None)
    rip_run.add_argument("--disc-index", type=int, default=0)
    rip_run.add_argument("--mock", action="store_true")
    rip_run.set_defaults(_cmd="rip_run")

    rip_titles = rip_sub.add_parser("titles", help="List persisted rip titles for a job")
    rip_titles.add_argument("job_id")
    rip_titles.set_defaults(_cmd="rip_titles")

    tmdb = sub.add_parser("tmdb", help="TMDB identification commands")
    tmdb_sub = tmdb.add_subparsers(dest="tmdb_command")

    tmdb_identify = tmdb_sub.add_parser("identify", help="Identify TMDB candidates for a job")
    tmdb_identify.add_argument("job_id")
    tmdb_identify.set_defaults(_cmd="tmdb_identify")

    tmdb_candidates = tmdb_sub.add_parser("candidates", help="List TMDB candidates for a job")
    tmdb_candidates.add_argument("job_id")
    tmdb_candidates.set_defaults(_cmd="tmdb_candidates")

    tmdb_search = tmdb_sub.add_parser("search", help="Search TMDB candidates with a manual query")
    tmdb_search.add_argument("job_id")
    tmdb_search.add_argument("query")
    tmdb_search.set_defaults(_cmd="tmdb_search")

    tmdb_show_search = tmdb_sub.add_parser(
        "show-search", help="Search TMDB for TV shows by name (no job required)"
    )
    tmdb_show_search.add_argument("query")
    tmdb_show_search.set_defaults(_cmd="tmdb_show_search")

    tmdb_show_seasons = tmdb_sub.add_parser(
        "show-seasons", help="List a show's seasons and episode counts"
    )
    tmdb_show_seasons.add_argument("tmdb_id", type=int)
    tmdb_show_seasons.add_argument("--disc-number", type=int, default=None)
    tmdb_show_seasons.add_argument("--discs-in-set", type=int, default=None)
    tmdb_show_seasons.set_defaults(_cmd="tmdb_show_seasons")

    tmdb_season_episodes = tmdb_sub.add_parser(
        "season-episodes", help="List one season's episodes, for picking a single-episode disc"
    )
    tmdb_season_episodes.add_argument("tmdb_id", type=int)
    tmdb_season_episodes.add_argument("season_number", type=int)
    tmdb_season_episodes.set_defaults(_cmd="tmdb_season_episodes")

    tmdb_select = tmdb_sub.add_parser("select", help="Manually select TMDB candidate")
    tmdb_select.add_argument("job_id")
    tmdb_select.add_argument("media_type", choices=["tv", "movie"])
    tmdb_select.add_argument("tmdb_id", type=int)
    tmdb_select.add_argument("--slot-index", type=int, default=None)
    tmdb_select.add_argument(
        "--rip-title-id",
        type=int,
        default=None,
        help="Rip title (rip_titles.id) to name this movie slot from",
    )
    tmdb_select.set_defaults(_cmd="tmdb_select")

    mapping = sub.add_parser("mapping", help="Episode mapping commands")
    mapping_sub = mapping.add_subparsers(dest="mapping_command")
    mapping_analyze = mapping_sub.add_parser("analyze-menu", help="Analyze DVD menu and cache artifacts")
    mapping_analyze.add_argument("job_id")
    mapping_run = mapping_sub.add_parser("run", help="Generate episode mappings for a job")
    mapping_run.add_argument("job_id")
    mapping_override = mapping_sub.add_parser("override", help="Set manual mapping override")
    mapping_override.add_argument("mapping_id", type=int)
    mapping_override.add_argument("episode_start", type=int)
    mapping_override.add_argument("episode_end", type=int)
    mapping_override.add_argument(
        "--season",
        type=int,
        default=None,
        help="Season this episode belongs to; needed on a compilation, which spans seasons",
    )
    mapping_ignore = mapping_sub.add_parser("ignore", help="Mark a mapping row as ignored/extras")
    mapping_ignore.add_argument("mapping_id", type=int)
    mapping_source = mapping_sub.add_parser("source-override", help="Set manual mapping source file override")
    mapping_source.add_argument("mapping_id", type=int)
    mapping_source.add_argument("rip_title_id", type=int)
    mapping_list = mapping_sub.add_parser("list", help="List mappings for a job")
    mapping_list.add_argument("job_id")

    split = sub.add_parser("split", help="Split planning/execution commands")
    split_sub = split.add_subparsers(dest="split_command")
    split_plan = split_sub.add_parser("plan", help="Plan split segments for combined episodes")
    split_plan.add_argument("job_id")
    split_run = split_sub.add_parser("run", help="Execute split segments")
    split_run.add_argument("job_id")
    split_override = split_sub.add_parser("override", help="Manual split timestamps")
    split_override.add_argument("split_plan_id", type=int)
    split_override.add_argument("--start", type=float, default=None)
    split_override.add_argument("--end", type=float, default=None)
    split_list = split_sub.add_parser("list", help="List split plans for a job")
    split_list.add_argument("job_id")

    finalize = sub.add_parser("finalize", help="Finalize Plex naming and local placement")
    finalize.add_argument("job_id")

    transfer = sub.add_parser("transfer", help="Copy finalized files to NAS")
    transfer.add_argument("job_id")

    pipeline = sub.add_parser("pipeline", help="Run/resume full pipeline")
    pipeline_sub = pipeline.add_subparsers(dest="pipeline_command")
    pipeline_run = pipeline_sub.add_parser("run", help="Run from current stage")
    pipeline_run.add_argument("job_id")
    pipeline_run.add_argument("--mock-rip", action="store_true")
    pipeline_resume = pipeline_sub.add_parser("resume-all", help="Resume all incomplete jobs")
    pipeline_resume.add_argument("--mock-rip", action="store_true")

    rescue_parser = sub.add_parser("rescue", help="Rescue imaging: a resumable sector copy of a disc")
    rescue_sub = rescue_parser.add_subparsers(dest="rescue_command", required=True)
    rescue_image = rescue_sub.add_parser("image", help="Copy a disc to an image file, resuming an earlier copy")
    rescue_image.add_argument("--drive", required=True, help="Drive letter, e.g. D:")
    rescue_image.add_argument("--out", required=True, help="Folder for disc.iso and disc.map.json")
    rescue_image.add_argument(
        "--as-files",
        action="store_true",
        help="Copy the disc's files into <out>/disc instead of making an image (Blu-rays; needs no administrator)",
    )
    rescue_image.add_argument("--retry-passes", type=int, default=2)
    rescue_image.add_argument("--max-minutes", type=float, default=0.0, help="Stop after this long; 0 = no limit")
    rescue_image.add_argument(
        "--settle-minutes", type=float, default=30.0, help="Time allowed on parts that would not read; 0 = no limit"
    )
    rescue_status = rescue_sub.add_parser("status", help="Report what an image holds so far")
    rescue_status.add_argument("--out", required=True)

    return parser


def _run_rescue_command(args) -> int:
    """
    Image a disc outside any job. Progress goes to stderr; stdout is one JSON
    document, as for every other command.
    """
    from autorippr import rescue
    from autorippr.rip import _disc_identity

    out = Path(args.out)
    as_files = bool(getattr(args, "as_files", False))
    image_path, map_path = out / ("disc" if as_files else "disc.iso"), out / "disc.map.json"
    if args.rescue_command == "status":
        state = rescue.load_state(map_path)
        if not state:
            print(json.dumps({"found": False, "map": str(map_path)}, indent=2))
            return 0
        m = state["map"]
        print(
            json.dumps(
                {
                    "found": True,
                    "disc": state.get("disc"),
                    "stats": state.get("stats"),
                    "total_sectors": m.total_sectors,
                    "good_sectors": m.count(rescue.GOOD),
                    "bad_sectors": m.count(rescue.BAD),
                    "suspect_sectors": m.count(rescue.SUSPECT),
                    "untried_sectors": m.count(rescue.UNTRIED),
                    "good_percent": round(100.0 * m.count(rescue.GOOD) / max(1, m.total_sectors), 4),
                    "complete": m.complete,
                    "ranges": len(m.ranges()),
                },
                indent=2,
            )
        )
        return 0

    out.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.max_minutes * 60.0 if args.max_minutes > 0 else None

    def report(p: dict) -> None:
        total = max(1, int(p["total_sectors"]))
        rate = float(p.get("bytes_per_second") or 0.0) / 1048576.0
        print(
            f"{p['phase']:<28} {100.0 * p['good_sectors'] / total:7.3f}% good  "
            f"bad={p['bad_sectors']} suspect={p['suspect_sectors']} untried={p['untried_sectors']} "
            f"dropouts={p['dropouts']} at={p['position_sector']} {rate:.2f} MB/s",
            file=sys.stderr,
            flush=True,
        )

    def wait_for_disc() -> None:
        print("drive lost the disc; waiting 20s", file=sys.stderr, flush=True)
        time.sleep(20.0)

    def unlock(released) -> None:
        from autorippr.rip import unlock_drive_with_makemkv

        print("copy-protected sector refused; asking MakeMKV to open the disc", file=sys.stderr, flush=True)
        began = time.monotonic()
        ok = unlock_drive_with_makemkv(load_config(args.config), args.drive, released)
        print(f"drive {'released the sector' if ok else 'still locked'} after {time.monotonic() - began:.0f}s", file=sys.stderr, flush=True)

    try:
        if as_files:
            device = rescue.WindowsDiscFiles(args.drive.strip().rstrip("\\/") + "\\")
        else:
            device = rescue.WindowsDiscDevice(args.drive)
        result = rescue.rescue_disc(
            device,
            image_path,
            map_path,
            disc=_disc_identity(args.drive),
            options=rescue.RescueOptions(
                retry_passes=args.retry_passes,
                progress_every_seconds=10.0,
                settle_budget_seconds=args.settle_minutes * 60.0,
            ),
            should_continue=(lambda: time.monotonic() < deadline) if deadline else None,
            on_progress=report,
            wait_for_disc=wait_for_disc,
            unlock=unlock,
            layout=device.layout if as_files else None,
        )
    except rescue.RescueLocked as exc:
        print(f"Rescue error: the drive would not release copy-protected sectors: {exc}", file=sys.stderr)
        return 5
    except rescue.RescueCancelled:
        print(json.dumps({"stopped": True, "reason": "time limit", "image": str(image_path)}, indent=2))
        return 0
    except (rescue.DeviceGone, rescue.ReadError, OSError) as exc:
        print(f"Rescue error: {exc}", file=sys.stderr)
        return 5
    state = rescue.load_state(map_path)
    gaps = [(a, n) for a, n, status in state["map"].ranges() if status != rescue.GOOD] if state else []
    unread_files = [
        {"file": path, "sectors": count}
        for path, count in rescue.files_missing_sectors(
            device.layout.spans() if as_files else rescue.image_files(image_path), gaps
        )
    ]
    print(json.dumps(dict(result.to_dict(), image=str(image_path), unread_files=unread_files), indent=2))
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "rescue":
        return _run_rescue_command(args)

    if args.command == "makemkv-status":
        raw = _load_json_file(Path(args.config)) or {}
        makemkv_path = str(os.getenv("MAKEMKV_PATH") or raw.get("makemkv_path") or "").strip()
        print(json.dumps(get_makemkv_status(makemkv_path), indent=2))
        return 0

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    configure_logging(cfg.log_path, level="INFO")
    log = get_logger("cli")
    conn = open_db(cfg.db_path)

    if args.command in (None, "validate-config"):
        print("Configuration valid.")
        print(f"DB: {cfg.db_path}")
        print(f"Log: {cfg.log_path}")
        return 0

    if args.command == "notify-test":
        result = send_notification(
            cfg,
            EVENT_TEST,
            "Auto-Ripper test",
            "Notifications are working. You will hear from Auto-Ripper when a job needs you, fails, or finishes.",
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "job":
        if args.job_command == "create":
            job_id = create_job(
                conn,
                disc_label=args.disc_label,
                optical_drive=args.optical_drive,
                media_type=args.media_type,
                movie_mode=args.movie_mode,
                disc_scope=args.disc_scope,
                include_specials=bool(getattr(args, "include_specials", False)),
                season_number=args.season_number,
                episode_range_start=args.episode_range_start,
                episode_range_end=args.episode_range_end,
            )
            # A show chosen in the card is an answer already given; asking for
            # it again after the rip is the delay this avoids.
            show_id = getattr(args, "tmdb_show_id", None)
            if show_id:
                try:
                    preselect_tv_show(conn, cfg, job_id, int(show_id))
                except TmdbError as exc:
                    print(f"Warning: could not pre-select show {show_id}: {exc}", file=sys.stderr)
            print(job_id)
            return 0

        if args.job_command == "set-profile":
            update_job_disc_profile(
                conn,
                args.job_id,
                args.disc_scope,
                args.movie_mode,
                args.include_specials,
                args.season_number,
                args.episode_range_start,
                args.episode_range_end,
            )
            print(f"Updated disc profile for {args.job_id}")
            return 0

        if args.job_command == "advance":
            try:
                transition_job(conn, args.job_id, args.to_status, args.error_message)
            except InvalidTransitionError as exc:
                print(f"State error: {exc}", file=sys.stderr)
                return 3
            print(f"{args.job_id} -> {args.to_status}")
            return 0

        if args.job_command == "show":
            job = get_job(conn, args.job_id)
            if job is None:
                print("Job not found.", file=sys.stderr)
                return 4
            logs = list_job_logs(conn, args.job_id)
            print(json.dumps({"job": _normalize_job_row(job), "logs": logs}, indent=2))
            return 0

        if args.job_command == "snapshot":
            job = get_job(conn, args.job_id)
            if job is None:
                print("Job not found.", file=sys.stderr)
                return 4
            logs = list_job_logs(conn, args.job_id)
            tmdb_rows = conn.execute(
                """
                SELECT tmdb_id, media_type, title, year, score, score_breakdown_json, selected, manual_override
                FROM tmdb_candidates
                WHERE job_id = ?
                ORDER BY score DESC, id ASC
                """,
                (args.job_id,),
            ).fetchall()
            mapping_rows = conn.execute(
                """
                SELECT
                    em.id,
                    em.rip_title_id,
                    rt.title_id,
                    rt.source_file,
                    em.season_number,
                    em.episode_start,
                    em.episode_end,
                    em.tmdb_episode_ids_json,
                    em.episode_titles_json,
                    em.confidence,
                    em.reason,
                    em.manual_override,
                    em.needs_split
                FROM episode_mappings em
                LEFT JOIN rip_titles rt ON rt.id = em.rip_title_id
                WHERE em.job_id = ?
                ORDER BY em.id ASC
                """,
                (args.job_id,),
            ).fetchall()
            split_rows = conn.execute(
                """
                SELECT id, mapping_id, source_file, segment_index, start_seconds, end_seconds,
                       chapter_start, chapter_end, output_file, status, error_message
                FROM split_plans
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (args.job_id,),
            ).fetchall()
            output_rows = conn.execute(
                """
                SELECT id, local_path, nas_path, transfer_status, transfer_attempts, last_error
                FROM outputs
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (args.job_id,),
            ).fetchall()
            rip_title_rows = conn.execute(
                """
                SELECT id, title_id, duration_seconds, chapter_count, source_file, raw_metadata_json
                FROM rip_titles
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (args.job_id,),
            ).fetchall()
            selected_media = conn.execute(
                """
                SELECT media_type, tmdb_id, title, year, season_number, order_mode, created_at, updated_at
                FROM job_selected_media
                WHERE job_id = ?
                LIMIT 1
                """,
                (args.job_id,),
            ).fetchone()
            job = _normalize_job_row(_sync_movie_job_status(job, selected_media))
            selected_movies = conn.execute(
                """
                SELECT slot_index, tmdb_id, title, year, rip_title_id, created_at, updated_at
                FROM job_selected_movies
                WHERE job_id = ?
                ORDER BY slot_index ASC
                """,
                (args.job_id,),
            ).fetchall()
            season_episodes, all_season_episodes = _episode_pools_for_snapshot(
                conn, cfg, job, selected_media
            )
            staging_job_root = Path(cfg.staging_root) / "jobs" / args.job_id
            menu_analysis = _load_json_file(staging_job_root / "menu_analysis" / "menu_analysis.json")
            bundle_association = _load_json_file(staging_job_root / "menu_analysis" / "bundle_association.json")
            dvdnav_menu = _load_json_file(staging_job_root / "dvdnav_menu" / "dvdnav_menu.json")
            progress_row = get_progress(conn, args.job_id)
            review_state = _build_review_state(
                cfg=cfg,
                job=job,
                logs=logs,
                progress_row=progress_row,
                selected_media=selected_media,
                selected_movies=[dict(r) for r in selected_movies],
                tmdb_rows=tmdb_rows,
                mapping_rows=mapping_rows,
                rip_title_rows=rip_title_rows,
                bundle_association=bundle_association,
                tmdb_threshold=float(cfg.tmdb_confidence_threshold),
            )
            progress_state = _build_progress_state(
                cfg=cfg,
                job=job,
                progress_row=progress_row,
                output_rows=output_rows,
                job_id=args.job_id,
            )
            print(
                json.dumps(
                    {
                        "job": job,
                        "logs": logs,
                        "selected_media": dict(selected_media) if selected_media else None,
                        "selected_movies": [dict(r) for r in selected_movies],
                        "movie_slot_sources": _movie_slot_sources(conn, job, selected_movies),
                        "title_versions": describe_title_versions(conn, cfg, job),
                        "season_episodes": season_episodes,
                        "all_season_episodes": all_season_episodes,
                        "tmdb_candidates": [dict(r) for r in tmdb_rows],
                        "episode_mappings": [dict(r) for r in mapping_rows],
                        "split_plans": [dict(r) for r in split_rows],
                        "outputs": [dict(r) for r in output_rows],
                        "rip_titles": [dict(r) for r in rip_title_rows],
                        "menu_analysis": menu_analysis,
                        "bundle_association": bundle_association,
                        "dvdnav_menu": dvdnav_menu,
                        "review_state": review_state,
                        "progress_state": progress_state,
                        "storage": _build_storage_state(cfg, args.job_id),
                    },
                    indent=2,
                )
            )
            return 0

        if args.job_command == "list":
            jobs = [_normalize_job_row(job) for job in list_jobs(conn)]
            for job in jobs:
                job["has_local_artifacts"] = _job_has_local_artifacts(cfg.staging_root, str(job["id"]))
            print(json.dumps({"jobs": jobs}, indent=2))
            return 0

        if args.job_command == "delete":
            try:
                result = delete_job(conn, cfg.staging_root, args.job_id)
            except JobDeleteError as exc:
                print(f"Job delete error: {exc}", file=sys.stderr)
                return 12
            print(json.dumps(result, indent=2))
            return 0

        if args.job_command == "cancel":
            try:
                result = cancel_job(conn, args.job_id)
            except JobDeleteError as exc:
                print(f"Job cancel error: {exc}", file=sys.stderr)
                return 12
            print(json.dumps(result, indent=2))
            return 0

        if args.job_command == "reclaimable":
            print(json.dumps(summarize_reclaimable(conn, cfg.staging_root), indent=2))
            return 0

        if args.job_command == "reclaim-all":
            result = reclaim_completed_jobs(conn, cfg.staging_root)
            print(json.dumps(result, indent=2))
            return 0

        if args.job_command == "clear-local":
            try:
                result = clear_job_local_artifacts(conn, cfg.staging_root, args.job_id)
            except JobDeleteError as exc:
                print(f"Job cleanup error: {exc}", file=sys.stderr)
                return 12
            print(json.dumps(result, indent=2))
            return 0

        if args.job_command == "rebuild-output":
            job = get_job(conn, args.job_id)
            if job is None:
                print("Job not found.", file=sys.stderr)
                return 4
            # clear_job_output_artifacts deletes the NAS copies as well as the
            # local ones, and finalize rebuilds from the staged rip -- which is
            # reclaimed once a job completes. On a finished job whose staging
            # has been freed, this command would therefore delete the only
            # copies and then have nothing to rebuild them from. Check first.
            staged = list(
                (Path(cfg.staging_root) / "jobs" / args.job_id / "rip_output").glob("*.mkv")
            )
            if not staged:
                print(
                    "Refusing to rebuild: no staged rip remains for this job, so the "
                    "existing outputs are the only copies and clearing them would lose "
                    "them. Re-rip the disc first, or rename the files in place.",
                    file=sys.stderr,
                )
                return 12
            try:
                cleanup = clear_job_output_artifacts(conn, args.job_id)
                manifest = finalize_job_outputs(conn, cfg, args.job_id)
                transfer = transfer_job_outputs(conn, cfg, args.job_id)
                if not transfer["errors"]:
                    conn.execute(
                        "UPDATE jobs SET status = 'done', current_stage = 'done' WHERE id = ?",
                        (args.job_id,),
                    )
                    conn.commit()
                print(json.dumps({"cleanup": cleanup, "manifest": manifest, "transfer": transfer}, indent=2))
                return 0
            except (JobDeleteError, NamingError, TransferError) as exc:
                print(f"Rebuild output error: {exc}", file=sys.stderr)
                return 12

        if args.job_command == "remap-remote":
            try:
                result = remap_job_remote_output(conn, cfg, args.job_id)
            except JobDeleteError as exc:
                print(f"Remote remap error: {exc}", file=sys.stderr)
                return 12
            print(json.dumps(result, indent=2))
            return 0

    if args.command == "rip":
        if args.rip_command == "choose-version":
            try:
                print(json.dumps(choose_title_version(conn, cfg, args.job_id, args.title_id), indent=2))
                return 0
            except RipError as exc:
                print(f"Rip error: {exc}", file=sys.stderr)
                return 5
        if args.rip_command == "drives":
            print(json.dumps({"drives": discover_optical_drives()}, indent=2))
            return 0

        if args.rip_command == "titles":
            rows = conn.execute(
                """
                SELECT id, job_id, title_id, duration_seconds, chapter_count, source_file
                FROM rip_titles
                WHERE job_id = ?
                ORDER BY title_id ASC, id ASC
                """,
                (args.job_id,),
            ).fetchall()
            print(json.dumps({"rip_titles": [dict(r) for r in rows]}, indent=2))
            return 0

        if args.rip_command == "run":
            job = get_job(conn, args.job_id)
            if job is None:
                print("Job not found.", file=sys.stderr)
                return 4

            try:
                transition_job(conn, args.job_id, "ripping")
                result = execute_rip_job(
                    conn=conn,
                    cfg=cfg,
                    job_id=args.job_id,
                    optical_drive=args.optical_drive or job.get("optical_drive"),
                    disc_index=args.disc_index,
                    mock=args.mock,
                )
                transition_job(conn, args.job_id, "identifying")
                print(json.dumps(result, indent=2))
                return 0
            except InvalidTransitionError as exc:
                print(f"State error: {exc}", file=sys.stderr)
                return 3
            except RipError as exc:
                message = str(exc)
                try:
                    transition_job(conn, args.job_id, "error", message)
                except InvalidTransitionError:
                    conn.execute(
                        "UPDATE jobs SET status = 'error', error_message = ?, updated_at = datetime('now') WHERE id = ?",
                        (message, args.job_id),
                    )
                    conn.commit()
                print(f"Rip error: {message}", file=sys.stderr)
                return 5

    if args.command == "tmdb":
        if args.tmdb_command == "candidates":
            rows = conn.execute(
                """
                SELECT job_id, tmdb_id, media_type, title, year, score, score_breakdown_json, selected, manual_override
                FROM tmdb_candidates
                WHERE job_id = ?
                ORDER BY score DESC, id ASC
                """,
                (args.job_id,),
            ).fetchall()
            print(json.dumps({"tmdb_candidates": [dict(r) for r in rows]}, indent=2))
            return 0

        if args.tmdb_command == "select":
            try:
                selected = select_tmdb_candidate(
                    conn, args.job_id, args.tmdb_id, args.media_type, args.slot_index, args.rip_title_id
                )
            except TmdbError as exc:
                print(f"TMDB error: {exc}", file=sys.stderr)
                return 6
            print(json.dumps({"selected": selected}, indent=2))
            return 0

        if args.tmdb_command == "search":
            try:
                result = search_job_with_tmdb_query(conn, cfg, args.job_id, args.query)
            except TmdbError as exc:
                print(f"TMDB error: {exc}", file=sys.stderr)
                return 6
            print(json.dumps(result, indent=2))
            return 0

        if args.tmdb_command == "show-search":
            try:
                results = search_tv_shows(conn, cfg, args.query)
            except TmdbError as exc:
                print(f"TMDB error: {exc}", file=sys.stderr)
                return 6
            print(json.dumps({"query": args.query, "results": results}, indent=2))
            return 0

        if args.tmdb_command == "show-seasons":
            try:
                detail = fetch_tv_show_seasons(conn, cfg, args.tmdb_id)
            except TmdbError as exc:
                print(f"TMDB error: {exc}", file=sys.stderr)
                return 6
            # Attach a suggested range per season when the label told us which
            # disc of the set this is, so the UI can prefill it.
            for season in detail["seasons"]:
                # Specials are a grab-bag, not a run of episodes split across a
                # boxed set, so "disc 3 of 4" says nothing about which of them
                # are here.
                suggested = None if season["is_specials"] else suggest_episode_range(
                    season["episode_count"], args.disc_number, args.discs_in_set
                )
                season["suggested_range"] = (
                    {"start": suggested[0], "end": suggested[1]} if suggested else None
                )
            print(json.dumps(detail, indent=2))
            return 0

        if args.tmdb_command == "season-episodes":
            try:
                episodes = fetch_tmdb_tv_episodes(conn, cfg, args.tmdb_id, args.season_number)
            except TmdbError as exc:
                print(f"TMDB error: {exc}", file=sys.stderr)
                return 6
            print(json.dumps({"episodes": episodes}, indent=2))
            return 0

        if args.tmdb_command == "identify":
            job = get_job(conn, args.job_id)
            if job is None:
                print("Job not found.", file=sys.stderr)
                return 4

            try:
                if job["status"] == "identifying":
                    pass
                elif job["status"] == "ripping":
                    transition_job(conn, args.job_id, "identifying")
                elif job["status"] in ("queued", "error"):
                    print(
                        "Job must be at least in identifying-ready state (typically after rip).",
                        file=sys.stderr,
                    )
                    return 3

                result = identify_job_with_tmdb(conn, cfg, args.job_id)

                # progress state if confidently identified
                if not result["needs_review"]:
                    current = get_job(conn, args.job_id)
                    if current and current["status"] == "identifying":
                        transition_job(conn, args.job_id, "mapping")
                print(json.dumps(result, indent=2))
                return 0
            except (TmdbError, InvalidTransitionError) as exc:
                message = str(exc)
                try:
                    current = get_job(conn, args.job_id)
                    if current and current["status"] == "identifying":
                        transition_job(conn, args.job_id, "error", message)
                except InvalidTransitionError:
                    pass
                print(f"TMDB error: {message}", file=sys.stderr)
                return 6

    if args.command == "mapping":
        if args.mapping_command == "analyze-menu":
            try:
                result = analyze_dvd_menu(conn, cfg, args.job_id)
                print(json.dumps(result, indent=2))
                return 0
            except MappingError as exc:
                print(f"Mapping error: {exc}", file=sys.stderr)
                return 7
        if args.mapping_command == "run":
            try:
                result = map_job_episodes(conn, cfg, args.job_id)
                current = get_job(conn, args.job_id)
                if result.get("needs_review"):
                    # Mapping asked for confirmation, so this must stop here.
                    # Advancing regardless discarded the request entirely --
                    # and transition_job clears awaiting_review on the way past,
                    # so re-running mapping was a way to skip review without
                    # anyone choosing to. The UI's "rerun mapping" button goes
                    # through this same path.
                    set_awaiting_review(conn, args.job_id, True)
                elif current and current["status"] == "mapping":
                    if any(m.get("needs_split") for m in result["mappings"]):
                        transition_job(conn, args.job_id, "splitting")
                    else:
                        transition_job(conn, args.job_id, "renaming")
                print(json.dumps(result, indent=2))
                return 0
            except (MappingError, TmdbError, InvalidTransitionError) as exc:
                print(f"Mapping error: {exc}", file=sys.stderr)
                return 7

        if args.mapping_command == "override":
            mapping_row = conn.execute(
                "SELECT job_id, season_number FROM episode_mappings WHERE id = ? LIMIT 1",
                (args.mapping_id,),
            ).fetchone()
            if not mapping_row:
                print("Mapping not found.", file=sys.stderr)
                return 7
            selected_media = conn.execute(
                """
                SELECT jsm.tmdb_id, COALESCE(j.season_number, jsm.season_number, 1) AS season_number
                FROM job_selected_media jsm
                JOIN jobs j ON j.id = jsm.job_id
                WHERE jsm.job_id = ?
                LIMIT 1
                """,
                (mapping_row["job_id"],),
            ).fetchone()
            if not selected_media:
                print("Selected media not found for mapping override.", file=sys.stderr)
                return 7
            # Which season to resolve the episode numbers against. On a
            # compilation the job has no season of its own, so the fallback
            # here was always 1 -- meaning an override on a season 3 row looked
            # its episodes up in season 1 and attached that season's titles.
            override_season = getattr(args, "season", None)
            if override_season is None:
                override_season = mapping_row["season_number"]
            if override_season is None:
                override_season = selected_media["season_number"] or 1
            season_episodes = fetch_tmdb_tv_episodes(
                conn,
                cfg,
                int(selected_media["tmdb_id"]),
                int(override_season),
            )
            if args.episode_end < args.episode_start:
                # An empty range would pass the resolution check below --
                # zero requested, zero resolved -- and crash renaming later.
                print(
                    f"Episode range E{args.episode_start}..E{args.episode_end} is inverted; "
                    "the end episode must not come before the start.",
                    file=sys.stderr,
                )
                return 7
            selected_numbers = list(range(args.episode_start, args.episode_end + 1))
            eps = [
                int(ep["id"])
                for ep in season_episodes
                if int(ep["episode_number"]) in selected_numbers
            ]
            if len(eps) != len(selected_numbers):
                print("Could not resolve TMDB episode IDs for the requested range.", file=sys.stderr)
                return 7
            payload = set_mapping_override(
                conn,
                cfg,
                mapping_id=args.mapping_id,
                episode_start=args.episode_start,
                episode_end=args.episode_end,
                tmdb_episode_ids=eps,
                reason="manual_override_cli",
                season_number=int(override_season),
            )
            print(json.dumps(payload, indent=2))
            return 0

        if args.mapping_command == "source-override":
            payload = set_mapping_source_override(
                conn,
                mapping_id=args.mapping_id,
                rip_title_id=args.rip_title_id,
                reason="manual_source_override_cli",
            )
            print(json.dumps(payload, indent=2))
            return 0

        if args.mapping_command == "ignore":
            payload = set_mapping_ignore(
                conn,
                mapping_id=args.mapping_id,
                reason="manual_ignore_cli",
            )
            print(json.dumps(payload, indent=2))
            return 0

        if args.mapping_command == "list":
            rows = conn.execute(
                """
                SELECT id, rip_title_id, season_number, episode_start, episode_end,
                       tmdb_episode_ids_json, episode_titles_json, confidence, reason, manual_override, needs_split
                FROM episode_mappings
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (args.job_id,),
            ).fetchall()
            print(json.dumps({"episode_mappings": [dict(r) for r in rows]}, indent=2))
            return 0

    if args.command == "split":
        if args.split_command == "plan":
            try:
                result = plan_splits_for_job(conn, args.job_id)
                print(json.dumps(result, indent=2))
                return 0
            except SplitError as exc:
                print(f"Split error: {exc}", file=sys.stderr)
                return 8

        if args.split_command == "run":
            try:
                result = execute_splits(conn, cfg, args.job_id)
                current = get_job(conn, args.job_id)
                if current and current["status"] == "splitting":
                    transition_job(conn, args.job_id, "renaming")
                print(json.dumps(result, indent=2))
                return 0
            except (SplitError, InvalidTransitionError) as exc:
                print(f"Split error: {exc}", file=sys.stderr)
                return 8

        if args.split_command == "override":
            try:
                result = set_manual_split_timestamps(
                    conn, args.split_plan_id, args.start, args.end
                )
                print(json.dumps(result, indent=2))
                return 0
            except SplitError as exc:
                print(f"Split error: {exc}", file=sys.stderr)
                return 8

        if args.split_command == "list":
            rows = conn.execute(
                """
                SELECT id, mapping_id, source_file, segment_index, start_seconds, end_seconds,
                       chapter_start, chapter_end, output_file, status
                FROM split_plans
                WHERE job_id = ?
                ORDER BY id ASC
                """,
                (args.job_id,),
            ).fetchall()
            print(json.dumps({"split_plans": [dict(r) for r in rows]}, indent=2))
            return 0

    if args.command == "finalize":
        try:
            result = finalize_job_outputs(conn, cfg, args.job_id)
            current = get_job(conn, args.job_id)
            if current and current["status"] == "renaming":
                transition_job(conn, args.job_id, "copying")
            print(json.dumps(result, indent=2))
            return 0
        except (NamingError, InvalidTransitionError) as exc:
            print(f"Finalize error: {exc}", file=sys.stderr)
            return 9

    if args.command == "transfer":
        try:
            result = transfer_job_outputs(conn, cfg, args.job_id)
            current = get_job(conn, args.job_id)
            if current and current["status"] == "copying" and not result["errors"]:
                transition_job(conn, args.job_id, "done")
            print(json.dumps(result, indent=2))
            return 0
        except (TransferError, InvalidTransitionError) as exc:
            print(f"Transfer error: {exc}", file=sys.stderr)
            return 10

    if args.command == "pipeline":
        if args.pipeline_command == "run":
            try:
                job = get_job(conn, args.job_id)
                if not job:
                    print("Job not found.", file=sys.stderr)
                    return 4
                result = run_pipeline_for_job(conn, cfg, args.job_id, mock_rip=args.mock_rip)
                print(json.dumps({"job_id": args.job_id, **result}, indent=2))
                return 0
            except (
                InvalidTransitionError,
                RipError,
                TmdbError,
                MappingError,
                SplitError,
                NamingError,
                TransferError,
            ) as exc:
                print(f"Pipeline error: {exc}", file=sys.stderr)
                return 11
            except Exception:
                # An unexpected exception here used to escape main() and take
                # the process down with a traceback that went nowhere, because
                # the UI spawns this detached with stderr discarded. The job
                # was left mid-stage with no error recorded anywhere.
                log.exception("pipeline run failed unexpectedly", extra={"job_id": args.job_id})
                traceback.print_exc(file=sys.stderr)
                return 11
        if args.pipeline_command == "resume-all":
            try:
                result = resume_incomplete_jobs(conn, cfg, mock_rip=args.mock_rip)
                print(json.dumps({"results": result}, indent=2))
                return 0
            except Exception as exc:
                print(f"Pipeline resume error: {exc}", file=sys.stderr)
                return 11

    log.error("Unknown command")
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

