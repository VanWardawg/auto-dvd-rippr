import calendar
import csv
import json
import platform
import queue
import re
import sqlite3
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from io import StringIO
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig
from .makemkv import (
    feature_versions,
    parse_audio_languages,
    source_name,
    PROGRESS_MAX,
    adaptive_episode_window,
    build_title_candidates,
    overall_fraction,
    parse_progress_line,
    select_titles,
    typical_episode_runtime_minutes,
)
from .progress import clear_progress, upsert_progress
from .logger import get_logger
from .state import append_job_log, get_job, now_iso, set_awaiting_review
from .tmdb import lookup_movie_runtime_minutes


log = get_logger("rip")

MAKEMKV_BETA_KEY_URL = "https://forum.makemkv.com/forum/viewtopic.php?f=5&t=1053"

# Ripping writes the selected titles, and finalizing can hold a second copy
# briefly before the transfer clears it. Ask for more room than the raw size.
SPACE_HEADROOM_FACTOR = 2.2


class RipError(RuntimeError):
    pass


@dataclass(frozen=True)
class RipTitleMetadata:
    title_id: int
    duration_seconds: float | None
    chapter_count: int | None
    source_file: str
    raw_metadata: dict[str, Any]


def discover_optical_drives() -> list[dict[str, Any]]:
    if platform.system().lower() != "windows":
        return []

    import ctypes  # Windows-specific runtime call

    kernel32 = ctypes.windll.kernel32
    drives_bitmask = kernel32.GetLogicalDrives()
    DRIVE_CDROM = 5

    results: list[dict[str, Any]] = []
    for idx in range(26):
        if not (drives_bitmask & (1 << idx)):
            continue

        letter = f"{chr(65 + idx)}:"
        root = f"{letter}\\"
        drive_type = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        if drive_type != DRIVE_CDROM:
            continue

        volume_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_ulong()
        max_component = ctypes.c_ulong()
        flags = ctypes.c_ulong()

        has_media = bool(
            kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root),
                volume_name,
                260,
                ctypes.byref(serial),
                ctypes.byref(max_component),
                ctypes.byref(flags),
                fs_name,
                260,
            )
        )

        results.append(
            {
                "drive": letter,
                "root": root,
                "has_media": has_media,
                "volume_label": volume_name.value if has_media else "",
                "volume_serial": int(serial.value) if has_media else 0,
            }
        )
    return results


def eject_drive(optical_drive: str | None) -> bool:
    """
    Open the drive tray so the next disc can go straight in.

    Uses the Windows MCI interface via ctypes rather than shelling out, so no
    console window flashes and no extra dependency is needed. Returns False
    rather than raising: failing to eject must never fail a completed rip.
    """
    if platform.system().lower() != "windows":
        return False

    try:
        import ctypes  # Windows-specific runtime call

        alias = "autorippr_eject"
        letter = (optical_drive or "").strip().rstrip("\/")
        if letter:
            open_cmd = f"open {letter} type cdaudio alias {alias}"
        else:
            open_cmd = f"open cdaudio alias {alias}"

        mci = ctypes.windll.winmm.mciSendStringW
        if mci(open_cmd, None, 0, None) != 0:
            return False
        try:
            return mci(f"set {alias} door open", None, 0, None) == 0
        finally:
            mci(f"close {alias}", None, 0, None)
    except Exception:
        return False


def get_makemkv_status(makemkv_path: str) -> dict[str, Any]:
    checked_at = datetime.now(timezone.utc).isoformat()
    resolved = _resolve_makemkv_cli_path(makemkv_path)
    if not makemkv_path.strip():
        return {
            "level": "ok",
            "message": "",
            "details": [],
            "build_version": None,
            "can_rip": None,
            "beta_key_expires_at": None,
            "days_until_expiry": None,
            "checked_at": checked_at,
            "source_url": MAKEMKV_BETA_KEY_URL,
        }

    if not resolved.exists():
        return {
            "level": "error",
            "message": f"MakeMKV executable not found: {makemkv_path}",
            "details": [],
            "build_version": None,
            "can_rip": False,
            "beta_key_expires_at": None,
            "days_until_expiry": None,
            "checked_at": checked_at,
            "source_url": MAKEMKV_BETA_KEY_URL,
        }

    probe = _probe_makemkv_local_status(resolved)
    beta_expiry = _fetch_makemkv_beta_key_expiry()
    details = list(probe.get("details") or [])
    level = "ok"
    message = ""
    can_rip = True

    if probe.get("issue") == "expired":
        level = "error"
        can_rip = False
        message = (
            "MakeMKV cannot rip because its beta key expired or the installed version is too old. "
            "Update MakeMKV or enter a valid registration key."
        )
    elif probe.get("issue") == "probe_failed":
        level = "warning"
        can_rip = None
        message = "Could not verify MakeMKV rip readiness automatically."

    days_until_expiry = beta_expiry.get("days_until_expiry") if beta_expiry else None
    beta_key_expires_at = beta_expiry.get("beta_key_expires_at") if beta_expiry else None
    if beta_expiry and days_until_expiry is not None:
        if days_until_expiry < 0:
            if level != "error":
                level = "warning"
                message = "The published MakeMKV beta key is past its listed expiry date. Refresh your beta key if you rely on it."
            details.append(f"Published beta key expiry: {beta_key_expires_at}")
        elif days_until_expiry <= 14 and level == "ok":
            level = "warning"
            if days_until_expiry == 0:
                message = "The published MakeMKV beta key expires today."
            elif days_until_expiry == 1:
                message = "The published MakeMKV beta key expires in 1 day."
            else:
                message = f"The published MakeMKV beta key expires in {days_until_expiry} days."
            details.append(f"Published beta key expiry: {beta_key_expires_at}")
    elif probe.get("online_error"):
        details.append(f"Could not refresh beta-key expiry info: {probe['online_error']}")

    if level == "ok":
        message = "MakeMKV looks ready."

    return {
        "level": level,
        "message": message,
        "details": details,
        "build_version": probe.get("build_version"),
        "can_rip": can_rip,
        "beta_key_expires_at": beta_key_expires_at,
        "days_until_expiry": days_until_expiry,
        "checked_at": checked_at,
        "source_url": MAKEMKV_BETA_KEY_URL,
    }


def execute_rip_job(
    conn,
    cfg: AppConfig,
    job_id: str,
    optical_drive: str | None = None,
    disc_index: int = 0,
    mock: bool = False,
) -> dict[str, Any]:
    staging_root = Path(cfg.staging_root)
    job_root = staging_root / "jobs" / job_id
    rip_output_dir = job_root / "rip_output"
    log_dir = job_root / "logs"
    rip_output_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    makemkv_log_path = log_dir / "makemkv.log"

    log_already_written = False
    if mock:
        mkv_files = _run_mock_rip(rip_output_dir)
        rip_log_text = "MOCK RIP MODE\nCreated fake MKV files for validation.\n"
        disc_info_by_title: dict[int, dict[str, Any]] = {}
    else:
        source_spec = _build_makemkv_source_spec(optical_drive, disc_index)
        _ensure_drive_available(conn, job_id, optical_drive)
        removed = _clear_stale_rip_output(rip_output_dir)
        if removed:
            append_job_log(
                conn=conn,
                job_id=job_id,
                level="WARNING",
                message=f"Removed {removed} stale rip output file(s) before retrying MakeMKV.",
                from_status=None,
                to_status=None,
            )
            conn.commit()
        scanned = _disc_info_for_rip(conn, cfg, job_id, source_spec, optical_drive, log_dir)
        if scanned is None:
            # The scan was skipped on purpose; "everything" is the plan, not a
            # fallback worth a warning.
            disc_info_by_title = {}
            selection, title_alternates = None, {}
        else:
            disc_info_by_title = scanned
            selection, title_alternates = _plan_title_selection(conn, cfg, job_id, disc_info_by_title)
        _ensure_space_for_rip(conn, cfg, job_id, disc_info_by_title, selection)

        _ensure_job_still_ripping(conn, job_id)
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=f"Starting MakeMKV rip{f' from {optical_drive}' if optical_drive else ''} to {rip_output_dir}",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        rip_log_text, exit_code = _rip_with_retries(
            conn=conn,
            job_id=job_id,
            auto_retries=cfg.rip_auto_retries,
            drive_retries=cfg.rip_drive_retries,
            drive_retry_seconds=cfg.rip_drive_retry_minutes * 60.0,
            optical_drive=optical_drive,
            stall_timeout_seconds=cfg.rip_stall_timeout_seconds,
            makemkv_path=cfg.makemkv_path,
            output_dir=rip_output_dir,
            log_path=makemkv_log_path,
            source_spec=source_spec,
            timeout_seconds=cfg.rip_timeout_seconds,
            title_ids=selection,
            title_alternates=title_alternates,
            min_title_seconds=cfg.rip_min_title_seconds,
        )
        log_already_written = True
        if exit_code != 0:
            raise RipError(_describe_makemkv_failure(rip_log_text, makemkv_log_path))
        mkv_files = sorted(rip_output_dir.glob("*.mkv"))

    if not mkv_files:
        raise RipError("Rip completed but no MKV files were found in staging output.")

    if not log_already_written:
        makemkv_log_path.write_text(rip_log_text, encoding="utf-8")
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"MakeMKV log saved: {makemkv_log_path}",
        from_status=None,
        to_status=None,
    )

    titles = _build_title_metadata(
        ffprobe_path=cfg.ffprobe_path,
        mkv_files=mkv_files,
        mock=mock,
        disc_info_by_title=disc_info_by_title,
    )
    if not mock:
        mismatches = _titles_not_matching_the_scan(titles, disc_info_by_title)
        if mismatches:
            # The saved scan no longer describes what the drive returns.
            _forget_disc_scan(log_dir)
            raise RipError(
                "MakeMKV saved a different title than the disc scan found, so the rip was not used: "
                + "; ".join(mismatches)
                + ". This usually means the drive hit read errors and MakeMKV renumbered the titles. "
                "Clean the disc and rip it again."
            )
    _persist_rip_titles(conn, job_id, titles)
    conn.commit()

    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Ripped {len(titles)} title(s) to {rip_output_dir}",
        from_status=None,
        to_status=None,
    )
    # The rip stage is over; leave no stale progress for the UI to show while
    # the job moves on to identify/map.
    clear_progress(conn, job_id)
    conn.commit()

    return {
        "job_id": job_id,
        "mock": mock,
        "rip_output_dir": str(rip_output_dir),
        "makemkv_log_path": str(makemkv_log_path),
        "titles_ripped": len(titles),
        "titles": [
            {
                "title_id": t.title_id,
                "duration_seconds": t.duration_seconds,
                "chapter_count": t.chapter_count,
                "source_file": t.source_file,
            }
            for t in titles
        ],
    }



def _expected_title_count_from_logs(conn, job_id: str) -> int | None:
    """
    How many titles the most recent rip planned to produce, from the job log.

    The selection plan is not persisted anywhere else, but it is always
    logged -- "Title selection: Selected 5 episode title(s) of 6." or
    "Title selection: All 5 title(s) look like episode content." -- and the
    most recent entry belongs to the rip being recovered. None means the plan
    is unknown, in which case recovery falls back to its other checks rather
    than refusing outright.
    """
    row = conn.execute(
        """
        SELECT message FROM job_logs
        WHERE job_id = ? AND message LIKE 'Title selection:%'
        ORDER BY id DESC LIMIT 1
        """,
        (job_id,),
    ).fetchone()
    if not row:
        return None
    message = str(row["message"] or "")
    match = re.search(r"Selected (\d+)", message) or re.search(r"All (\d+) title", message)
    return int(match.group(1)) if match else None


def recover_completed_rip(conn, cfg: AppConfig, job_id: str) -> dict[str, Any] | None:
    job_root = Path(cfg.staging_root) / "jobs" / job_id
    rip_output_dir = job_root / "rip_output"
    log_dir = job_root / "logs"
    makemkv_log_path = log_dir / "makemkv.log"
    if not rip_output_dir.exists() or not makemkv_log_path.exists():
        return None

    log_text = makemkv_log_path.read_text(encoding="utf-8", errors="replace")
    makemkv_said_done = "Copy complete." in log_text or "titles saved" in log_text

    mkv_files = sorted(rip_output_dir.glob("*.mkv"))
    if not mkv_files:
        return None

    # "Copy complete." is written per makemkvcon invocation, and a multi-title
    # rip runs one invocation per title -- so a pipeline killed *between*
    # titles leaves a log whose last invocation finished cleanly. One title of
    # five looked exactly like a completed rip, was recovered as such, and the
    # job sailed on to mapping with four episodes missing. The planned count
    # is in the job log; a recovery that cannot account for every planned
    # title is not a recovery.
    expected = _expected_title_count_from_logs(conn, job_id)
    if expected is not None and len(mkv_files) < expected:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message=(
                f"Not recovering a partial rip: {len(mkv_files)} of {expected} "
                "planned title(s) present. The disc will be re-ripped."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None

    disc_info_path = log_dir / "makemkv_disc_info.log"
    disc_info_by_title: dict[int, dict[str, Any]] = {}
    if disc_info_path.exists():
        try:
            disc_info_by_title = _parse_makemkv_info_output(disc_info_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            disc_info_by_title = {}

    titles = _build_title_metadata(
        ffprobe_path=cfg.ffprobe_path,
        mkv_files=mkv_files,
        mock=False,
        disc_info_by_title=disc_info_by_title,
    )
    if not titles:
        return None

    # MakeMKV's own "Copy complete." line is the normal proof that the rip
    # finished -- but that line only reaches the log if the process reading
    # MakeMKV's output is alive to write it. When the pipeline crashes
    # mid-rip, MakeMKV survives as an orphan and finishes the file perfectly,
    # leaving a complete, playable MKV beside a log truncated at the moment of
    # the crash. Refusing to recover that means re-ripping a disc whose rip is
    # already sitting on disk, finished.
    if not makemkv_said_done and not _durations_match_the_disc(titles, disc_info_by_title):
        return None
    if not _recovered_rip_is_the_chosen_version(conn, job_id, titles, disc_info_by_title):
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="Not recovering the existing rip: the disc has several versions of the movie and this is not the chosen one.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None
    if not _recovered_rip_is_the_chosen_set(conn, cfg, job_id, titles):
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="Not recovering the existing rip: it is not the set of titles chosen for this disc.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None
    mismatches = _titles_not_matching_the_scan(titles, disc_info_by_title)
    if mismatches:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="Not recovering the existing rip: " + "; ".join(mismatches) + ". The disc will be re-ripped.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None

    _persist_rip_titles(conn, job_id, titles)
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="WARNING",
        message=(
            f"Recovered completed rip from existing output. Titles={len(titles)}"
            + ("" if makemkv_said_done else " (log truncated; verified by duration)")
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()
    return {
        "job_id": job_id,
        "rip_output_dir": str(rip_output_dir),
        "makemkv_log_path": str(makemkv_log_path),
        "titles_ripped": len(titles),
        "titles": [
            {
                "title_id": t.title_id,
                "duration_seconds": t.duration_seconds,
                "chapter_count": t.chapter_count,
                "source_file": t.source_file,
            }
            for t in titles
        ],
    }



# A finished title matches the length the disc scan predicted; one cut short by
# a crash does not. 2% absorbs container overhead without admitting a partial.
RECOVERY_DURATION_TOLERANCE = 0.02


def _durations_match_the_disc(titles, disc_info_by_title: dict[int, dict[str, Any]]) -> bool:
    """
    Whether every ripped file is as long as the disc said its title would be.

    This is the completeness check for output whose log did not survive. A rip
    interrupted partway produces a short file, which is exactly what the
    missing completion marker was there to exclude -- so measuring length
    tests the same thing directly, and without depending on the log.
    """
    if not disc_info_by_title:
        return False
    expected = [
        candidate.duration_seconds
        for candidate in build_title_candidates(disc_info_by_title)
        if candidate.duration_seconds > 0
    ]
    if not expected:
        return False

    for title in titles:
        actual = float(getattr(title, "duration_seconds", 0) or 0)
        if actual <= 0:
            return False
        if not any(
            abs(actual - want) <= max(2.0, want * RECOVERY_DURATION_TOLERANCE)
            for want in expected
        ):
            return False
    return True


def _ensure_space_for_rip(
    conn,
    cfg: AppConfig,
    job_id: str,
    disc_info_by_title: dict[int, dict[str, Any]],
    title_ids: list[int] | None,
) -> None:
    """
    Refuse to start a rip that cannot fit, before spending the time on it.

    MakeMKV reports each title's size during the disc scan, so the space a rip
    needs is known before a byte is written. Discovering the shortfall an hour
    in leaves a part-written file and a disc to rip again; saying so up front
    costs nothing and names the fix.
    """
    if not disc_info_by_title:
        return

    try:
        free_bytes = shutil.disk_usage(cfg.staging_root).free
    except OSError:
        return  # Cannot tell; let the rip try.

    candidates = build_title_candidates(disc_info_by_title)
    wanted = candidates if title_ids is None else [c for c in candidates if c.title_id in set(title_ids)]
    needed = sum(c.size_bytes for c in wanted)
    if needed <= 0:
        return

    # Ripping writes the titles, and finalizing may place a second copy before
    # the transfer clears it, so require headroom rather than a bare fit.
    required = int(needed * SPACE_HEADROOM_FACTOR)
    if free_bytes >= required:
        return

    need_gb = required / (1024 ** 3)
    free_gb = free_bytes / (1024 ** 3)
    raise RipError(
        f"Not enough space in {cfg.staging_root}: this disc needs about "
        f"{need_gb:.1f} GB and {free_gb:.1f} GB is free. Free some space "
        "(completed jobs can be cleared from the sidebar) and start the job again."
    )


def _tmdb_episode_runtime_minutes(conn, cfg: AppConfig, job: dict[str, Any]) -> float | None:
    """
    What TMDB says this show's episodes run, for fitting the selection window.

    Only a TV job identified before its rip can answer -- which the TV path
    always is. Best effort throughout: a rip must never be blocked by a
    runtime lookup, so any failure here just means the configured window.
    """
    if str(job.get("media_type") or "tv") != "tv":
        return None
    try:
        selected = conn.execute(
            """
            SELECT tmdb_id, season_number FROM job_selected_media
            WHERE job_id = ? AND media_type = 'tv'
            LIMIT 1
            """,
            (str(job["id"]),),
        ).fetchone()
        if not selected:
            return None
        season = job.get("season_number") or selected["season_number"] or 1
        from .tmdb import fetch_tmdb_tv_episodes

        episodes = fetch_tmdb_tv_episodes(conn, cfg, int(selected["tmdb_id"]), int(season))
        return typical_episode_runtime_minutes(
            [float(ep.get("runtime") or 0) for ep in episodes]
        )
    except Exception:  # noqa: BLE001 -- enrichment only; the rip proceeds either way
        return None


def _plan_title_selection(
    conn,
    cfg: AppConfig,
    job_id: str,
    disc_info_by_title: dict[int, dict[str, Any]],
) -> tuple[list[int] | None, dict[int, list[int]]]:
    """
    Decide which titles to rip. None means "everything" (the fast path).

    Also returns each selected title's same-length fallbacks, so an unreadable
    copy of the feature can be retried against its twin.

    Ripping every title MakeMKV offers is the single largest avoidable cost in
    a collection migration: trailers, studio logos, language variants and
    "play all" tracks routinely add more data than the content itself.
    """
    if cfg.rip_title_selection == "all":
        return None, {}
    asking = cfg.rip_title_selection == "ask"
    if not disc_info_by_title:
        if asking:
            # Ripping everything is the very thing a person who asked to
            # choose wanted to avoid -- a "play all" track can double the rip
            # and is where struggling drives tend to hang.
            raise RipError(
                "The disc scan did not return a list of titles, so there was nothing to choose "
                "from and the rip was not started. Resume to scan the disc again; if the scan "
                "keeps failing, clean the disc or try another drive."
            )
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="No disc-info title data; ripping all titles.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None, {}

    job = get_job(conn, job_id) or {}
    candidates = build_title_candidates(disc_info_by_title)
    if asking:
        return _resolve_manual_selection(conn, cfg, job, candidates, disc_info_by_title)
    chosen = _resolve_version_choice(conn, cfg, job, candidates, disc_info_by_title)
    if chosen is not None:
        return chosen
    selection = _automatic_selection(conn, cfg, job, candidates)

    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Title selection: {selection.reason}",
        from_status=None,
        to_status=None,
    )
    if selection.skipped:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message="Skipping " + "; ".join(selection.skipped),
            from_status=None,
            to_status=None,
        )
    conn.commit()

    if selection.is_everything or not selection.title_ids:
        return None, {}
    return selection.title_ids, selection.alternates


def _automatic_selection(conn, cfg: AppConfig, job: dict[str, Any], candidates):
    """The titles worth ripping, judged from their lengths and TMDB's runtime."""
    job_id = str(job.get("id") or "")
    typical_runtime = _tmdb_episode_runtime_minutes(conn, cfg, job)
    min_minutes, max_minutes = adaptive_episode_window(
        typical_runtime, cfg.min_episode_minutes, cfg.max_episode_minutes
    )
    if min_minutes < cfg.min_episode_minutes:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=(
                f"TMDB says this show's episodes run ~{typical_runtime:.0f} min; "
                f"accepting titles down to {min_minutes:.0f} min instead of the "
                f"configured {cfg.min_episode_minutes:.0f}."
            ),
            from_status=None,
            to_status=None,
        )
    selection = select_titles(
        candidates,
        media_type=str(job.get("media_type") or "tv"),
        movie_mode=str(job.get("movie_mode") or "single"),
        min_episode_minutes=min_minutes,
        max_episode_minutes=max_minutes,
    )
    return selection


def _resolve_manual_selection(
    conn,
    cfg: AppConfig,
    job: dict[str, Any],
    candidates,
    disc_info_by_title: dict[int, dict[str, Any]],
) -> tuple[list[int], dict[int, list[int]]]:
    """
    The titles a person ticked, or a pause until they have ticked some.

    With rip_title_selection "ask" nothing is ripped on a guess: the first run
    after the scan records what automatic selection would have picked, as the
    starting ticks, and stops the job by raising TitleChoiceNeeded.
    """
    job_id = str(job["id"])
    row = conn.execute("SELECT * FROM job_rip_title_selection WHERE job_id = ?", (job_id,)).fetchone()
    picked = _match_chosen_titles(row, candidates, disc_info_by_title) if row else None
    if picked:
        ids = [c.title_id for c in picked]
        lengths = ", ".join(f"{c.title_id} ({_format_length(c.duration_seconds)})" for c in picked)
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            # Worded so _expected_title_count_from_logs can read the count.
            message=f"Title selection: Selected {len(ids)} title(s) you chose: {lengths}.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return ids, {}
    if row and row["chosen_json"]:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="The titles chosen earlier do not match the disc as scanned now; choose them again.",
            from_status=None,
            to_status=None,
        )

    selection = _automatic_selection(conn, cfg, job, candidates)
    every_id = [c.title_id for c in candidates]
    suggested = every_id if selection.is_everything or not selection.title_ids else list(selection.title_ids)
    conn.execute(
        """
        INSERT INTO job_rip_title_selection (job_id, suggested_json, play_all_json, chosen_json, updated_at)
        VALUES (?, ?, ?, NULL, ?)
        ON CONFLICT(job_id) DO UPDATE SET
            suggested_json = excluded.suggested_json,
            play_all_json = excluded.play_all_json,
            chosen_json = NULL,
            updated_at = excluded.updated_at
        """,
        (job_id, json.dumps(suggested), json.dumps(list(selection.play_all_ids)), now_iso()),
    )
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=(
            f"Disc scanned: {len(candidates)} title(s) found. Choose which to rip; "
            f"{len(suggested)} are ticked to start with."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()
    clear_progress(conn, job_id)
    set_awaiting_review(conn, job_id, True)
    raise TitleChoiceNeeded(f"Choose which of the {len(candidates)} titles on this disc to rip.")


def _match_chosen_titles(row, candidates, disc_info_by_title: dict[int, dict[str, Any]]):
    """The chosen titles in a fresh scan, or None if any of them is gone."""
    try:
        chosen = json.loads(row["chosen_json"] or "null")
    except (TypeError, ValueError):
        return None
    if not chosen:
        return None
    matched = []
    for entry in chosen:
        duration = float(entry.get("duration_seconds") or 0)
        source = str(entry.get("source") or "")
        fits = [
            c
            for c in candidates
            if abs(c.duration_seconds - duration) <= 5
            and (not source or source_name(disc_info_by_title.get(c.title_id, {})) == source)
            and c not in matched
        ]
        if not fits:
            return None
        # Prefer the same number when it still fits; otherwise the playlist
        # and length are what identify it.
        same_id = [c for c in fits if c.title_id == int(entry.get("title_id", -1))]
        matched.append((same_id or fits)[0])
    return sorted(matched, key=lambda c: c.title_id)


def choose_rip_titles(conn, cfg: AppConfig, job_id: str, title_ids: list[int]) -> dict[str, Any]:
    """Record which titles to rip; the next pipeline run rips exactly those."""
    info = _saved_disc_info(cfg, job_id)
    by_id = {c.title_id: c for c in build_title_candidates(info)}
    if not by_id:
        raise RipError("There is no disc scan for this job to choose titles from. Resume to scan the disc.")
    wanted = sorted(set(int(t) for t in title_ids))
    if not wanted:
        raise RipError("Choose at least one title to rip.")
    unknown = [t for t in wanted if t not in by_id]
    if unknown:
        raise RipError(f"Title(s) {', '.join(map(str, unknown))} are not on this disc.")
    chosen = [
        {
            "title_id": t,
            "source": source_name(info.get(t, {})),
            "duration_seconds": by_id[t].duration_seconds,
        }
        for t in wanted
    ]
    conn.execute(
        """
        INSERT INTO job_rip_title_selection (job_id, chosen_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(job_id) DO UPDATE SET
            chosen_json = excluded.chosen_json,
            updated_at = excluded.updated_at
        """,
        (job_id, json.dumps(chosen), now_iso()),
    )
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Titles chosen: {', '.join(map(str, wanted))}.",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    set_awaiting_review(conn, job_id, False)
    return {"job_id": job_id, "title_ids": wanted}


def describe_rip_title_choice(conn, cfg: AppConfig, job: dict[str, Any]) -> dict[str, Any] | None:
    """The titles on the disc and which are ticked, for the UI's picker."""
    row = conn.execute(
        "SELECT * FROM job_rip_title_selection WHERE job_id = ?", (str(job["id"]),)
    ).fetchone()
    if not row:
        return None
    info_path = Path(cfg.staging_root) / "jobs" / str(job["id"]) / "logs" / "makemkv_disc_info.log"
    try:
        text = info_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    info = _parse_makemkv_info_output(text)
    candidates = build_title_candidates(info)
    if not candidates:
        return None

    def ids(column: str) -> list[int]:
        try:
            value = json.loads(row[column] or "null")
        except (TypeError, ValueError):
            return []
        if not isinstance(value, list):
            return []
        return [int(v["title_id"] if isinstance(v, dict) else v) for v in value]

    chosen = ids("chosen_json")
    play_all = set(ids("play_all_json"))
    audio = parse_audio_languages(text)
    return {
        "pending": bool(job.get("awaiting_review")) and str(job.get("status")) == "ripping" and not chosen,
        "suggested_title_ids": ids("suggested_json"),
        "chosen_title_ids": chosen,
        "titles": [
            {
                "title_id": c.title_id,
                "name": c.name,
                "duration_seconds": c.duration_seconds,
                "chapter_count": c.chapter_count,
                "size_bytes": c.size_bytes,
                "audio_languages": audio.get(c.title_id, []),
                "source": source_name(info.get(c.title_id, {})),
                "play_all": c.title_id in play_all,
            }
            for c in sorted(candidates, key=lambda c: c.title_id)
        ],
    }


def _recovered_rip_is_the_chosen_set(conn, cfg: AppConfig, job_id: str, titles) -> bool:
    """Whether leftover output is exactly the titles a person chose."""
    if cfg.rip_title_selection != "ask":
        return True
    row = conn.execute("SELECT chosen_json FROM job_rip_title_selection WHERE job_id = ?", (job_id,)).fetchone()
    try:
        chosen = json.loads(row["chosen_json"] or "null") if row else None
    except (TypeError, ValueError):
        chosen = None
    if not chosen:
        return False
    return {int(t.title_id) for t in titles} == {int(c["title_id"]) for c in chosen}


class TitleChoiceNeeded(Exception):
    """The disc holds several cuts of the movie; the job waits for a pick."""


# A suggested cut must be this close to TMDB's runtime to be called the film.
SUGGESTION_TOLERANCE_MINUTES = 10.0


def _resolve_version_choice(
    conn,
    cfg: AppConfig,
    job: dict[str, Any],
    candidates,
    disc_info_by_title: dict[int, dict[str, Any]],
) -> tuple[list[int], dict[int, list[int]]] | None:
    """
    The title to rip when a single-movie disc has several cuts, or None.

    None means there is nothing to decide -- one cut, or not a single-movie
    job -- and normal selection applies. Several cuts and no choice yet pauses
    the job by raising TitleChoiceNeeded, before anything is ripped.
    """
    if str(job.get("media_type") or "") != "movie" or str(job.get("movie_mode") or "single") != "single":
        return None
    versions = feature_versions(candidates)
    if len(versions) < 2:
        return None

    job_id = str(job["id"])
    row = conn.execute("SELECT * FROM job_title_choice WHERE job_id = ?", (job_id,)).fetchone()
    picked = _match_chosen_version(row, versions, disc_info_by_title) if row else None
    if picked is not None:
        twins = [
            c.title_id
            for c in sorted(candidates, key=lambda c: (c.is_full_screen, -c.size_bytes, c.title_id))
            if c.title_id != picked.title_id and abs(c.duration_seconds - picked.duration_seconds) <= 5
        ]
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=(
                f"Title selection: ripping the chosen version, title {picked.title_id} "
                f"({_format_length(picked.duration_seconds)})."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return [picked.title_id], ({picked.title_id: twins} if twins else {})

    suggested = _suggest_version(conn, cfg, versions, disc_info_by_title)
    conn.execute(
        """
        INSERT INTO job_title_choice (job_id, suggested_title_id, suggested_runtime_minutes, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(job_id) DO UPDATE SET
            suggested_title_id = excluded.suggested_title_id,
            suggested_runtime_minutes = excluded.suggested_runtime_minutes,
            chosen_title_id = NULL,
            chosen_source = NULL,
            chosen_duration_seconds = NULL,
            updated_at = excluded.updated_at
        """,
        (job_id, suggested[0] if suggested else None, suggested[1] if suggested else None, now_iso()),
    )
    lengths = ", ".join(f"title {v.title_id} ({_format_length(v.duration_seconds)})" for v in versions)
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"This disc has {len(versions)} versions of the movie: {lengths}. Choose one to rip.",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    clear_progress(conn, job_id)
    set_awaiting_review(conn, job_id, True)
    raise TitleChoiceNeeded(f"Choose which version of the movie to rip ({lengths}).")


def _recovered_rip_is_the_chosen_version(conn, job_id: str, titles, disc_info_by_title) -> bool:
    """
    Whether leftover output may stand in for a rip on a multi-version disc.

    Recovery predates version choice: without this, Resume on a job whose
    last attempt ripped the longest cut would reuse that file and never ask.
    """
    job = get_job(conn, job_id) or {}
    if str(job.get("media_type") or "") != "movie" or str(job.get("movie_mode") or "single") != "single":
        return True
    versions = feature_versions(build_title_candidates(disc_info_by_title))
    if len(versions) < 2:
        return True
    row = conn.execute("SELECT * FROM job_title_choice WHERE job_id = ?", (job_id,)).fetchone()
    picked = _match_chosen_version(row, versions, disc_info_by_title) if row else None
    if picked is None:
        return False
    return all(
        abs(float(getattr(t, "duration_seconds", 0) or 0) - picked.duration_seconds) <= max(10.0, picked.duration_seconds * 0.05)
        for t in titles
    )


def _match_chosen_version(row, versions, disc_info_by_title: dict[int, dict[str, Any]]):
    """Find the chosen cut in a fresh scan: by source playlist, then by length."""
    source = str(row["chosen_source"] or "")
    duration = float(row["chosen_duration_seconds"] or 0)
    if not duration:
        return None
    for version in versions:
        same_length = abs(version.duration_seconds - duration) <= 5
        if same_length and (not source or source_name(disc_info_by_title.get(version.title_id, {})) == source):
            return version
    return None


def _suggest_version(conn, cfg: AppConfig, versions, disc_info_by_title) -> tuple[int, float] | None:
    """The cut whose length matches TMDB's runtime for the film, if one does."""
    queries: list[str] = []
    for version in versions:
        name = str((disc_info_by_title.get(version.title_id, {}).get("fields") or {}).get("2") or "")
        if name and name not in queries:
            queries.append(name)
    runtime = lookup_movie_runtime_minutes(conn, cfg, queries) if queries else None
    if not runtime:
        return None
    best = min(versions, key=lambda v: abs(v.duration_minutes - runtime))
    if abs(best.duration_minutes - runtime) > SUGGESTION_TOLERANCE_MINUTES:
        return None
    return best.title_id, runtime


def choose_title_version(conn, cfg: AppConfig, job_id: str, title_id: int) -> dict[str, Any]:
    """Record which cut to rip; the next pipeline run rips it."""
    info = _saved_disc_info(cfg, job_id)
    versions = feature_versions(build_title_candidates(info))
    picked = next((v for v in versions if v.title_id == title_id), None)
    if picked is None:
        raise RipError(f"Title {title_id} is not one of the movie versions on this disc.")
    conn.execute(
        """
        INSERT INTO job_title_choice (job_id, chosen_title_id, chosen_source, chosen_duration_seconds, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(job_id) DO UPDATE SET
            chosen_title_id = excluded.chosen_title_id,
            chosen_source = excluded.chosen_source,
            chosen_duration_seconds = excluded.chosen_duration_seconds,
            updated_at = excluded.updated_at
        """,
        (job_id, picked.title_id, source_name(info.get(picked.title_id, {})), picked.duration_seconds, now_iso()),
    )
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Version chosen: title {picked.title_id} ({_format_length(picked.duration_seconds)}).",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    set_awaiting_review(conn, job_id, False)
    return {"job_id": job_id, "title_id": picked.title_id, "duration_seconds": picked.duration_seconds}


def describe_title_versions(conn, cfg: AppConfig, job: dict[str, Any]) -> dict[str, Any] | None:
    """The cuts on a single-movie disc and the choice so far, for the UI."""
    if str(job.get("media_type") or "") != "movie" or str(job.get("movie_mode") or "single") != "single":
        return None
    info_path = Path(cfg.staging_root) / "jobs" / str(job["id"]) / "logs" / "makemkv_disc_info.log"
    try:
        text = info_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    info = _parse_makemkv_info_output(text)
    versions = feature_versions(build_title_candidates(info))
    if len(versions) < 2:
        return None
    row = conn.execute("SELECT * FROM job_title_choice WHERE job_id = ?", (str(job["id"]),)).fetchone()
    audio = parse_audio_languages(text)
    chosen = int(row["chosen_title_id"]) if row and row["chosen_title_id"] is not None else None
    return {
        # Needs the row: an "ask" job waiting on its own picker must not show
        # this one too.
        "pending": row is not None
        and bool(job.get("awaiting_review"))
        and str(job.get("status")) == "ripping"
        and chosen is None,
        "chosen_title_id": chosen,
        "suggested_title_id": row["suggested_title_id"] if row else None,
        "tmdb_runtime_minutes": row["suggested_runtime_minutes"] if row else None,
        "versions": [
            {
                "title_id": v.title_id,
                "duration_seconds": v.duration_seconds,
                "chapter_count": v.chapter_count,
                "size_bytes": v.size_bytes,
                "audio_languages": audio.get(v.title_id, []),
                "source": source_name(info.get(v.title_id, {})),
            }
            for v in versions
        ],
    }


def _saved_disc_info(cfg: AppConfig, job_id: str) -> dict[int, dict[str, Any]]:
    path = Path(cfg.staging_root) / "jobs" / job_id / "logs" / "makemkv_disc_info.log"
    try:
        return _parse_makemkv_info_output(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


# A drive that has just been handed a disc often answers MakeMKV's first reads
# with "Scsi error - MEDIUM ERROR:NO SEEK COMPLETE", and MakeMKV gives up with
# "Failed to open disc". The same disc opens fine a minute later, which used to
# mean the job sat in error until someone noticed and pressed Resume.
DISC_OPEN_ATTEMPTS = 3
DISC_OPEN_RETRY_DELAY_SECONDS = 30.0


def _could_not_open_disc(makemkv_output: str) -> bool:
    return "failed to open disc" in makemkv_output.lower()


def _needs_registration(makemkv_output: str) -> bool:
    """
    Whether MakeMKV refused the disc because it is not registered.

    Blu-rays are shareware functionality. With no key and no evaluation
    running, MakeMKV asks "Do you want to start evaluation period now?" --
    a question nobody can answer in robot mode -- and then reports the same
    "Failed to open disc" as a drive that is still spinning up. A Mamma Mia
    Blu-ray was retried nine times, and blamed on the drive selection, the
    morning after a beta key lapsed.
    """
    lowered = makemkv_output.lower()
    return "functionality is shareware" in lowered or "evaluation period has expired" in lowered


def _wait_for_drive(conn, job_id: str, seconds: float) -> None:
    """Sleep between attempts without making the job uncancellable."""
    deadline = time.monotonic() + seconds
    while True:
        _ensure_job_still_ripping(conn, job_id)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def _log_open_retry(conn, job_id: str, what: str, attempt: int) -> None:
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="WARNING",
        message=(
            f"MakeMKV could not open the disc for the {what} (attempt {attempt} of "
            f"{DISC_OPEN_ATTEMPTS}); waiting {DISC_OPEN_RETRY_DELAY_SECONDS:.0f}s for the "
            "drive to settle, then trying again."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()


def _scan_disc_with_retries(
    conn, cfg: AppConfig, job_id: str, source_spec: str, optical_drive: str | None
) -> tuple[str, dict[int, dict[str, Any]]]:
    """
    The disc-info scan, retried while the drive fails to open the disc.

    A scan that failed or timed out returns no text; one that ran but could not
    open the disc returns MakeMKV's output with "Failed to open disc". Both are
    retried. A scan that opened the disc and found nothing is an answer, not a
    failure, and is returned at once.
    """
    for attempt in range(1, DISC_OPEN_ATTEMPTS + 1):
        text, by_title = _read_makemkv_disc_info(
            makemkv_path=cfg.makemkv_path,
            source_spec=source_spec,
            timeout_seconds=_disc_scan_timeout_seconds(cfg, optical_drive),
            min_title_seconds=cfg.rip_min_title_seconds,
        )
        opened = bool(text) and not _could_not_open_disc(text)
        if by_title or opened or attempt == DISC_OPEN_ATTEMPTS or _needs_registration(text):
            return text, by_title
        _log_open_retry(conn, job_id, "disc scan", attempt)
        _wait_for_drive(conn, job_id, DISC_OPEN_RETRY_DELAY_SECONDS)
    return "", {}


def _failure_is_permanent(log_text: str) -> bool:
    """Failures another attempt cannot fix, so retrying only wastes the time."""
    lowered = log_text.lower()
    return (
        _needs_registration(log_text)
        or "version is too old" in lowered
        or "temporary key has expired" in lowered
        or "no such file or directory" in lowered
        or "access denied" in lowered
    )


def _drive_lost_the_disc(log_text: str) -> bool:
    """
    Whether the drive stopped seeing the disc, as opposed to failing to read it.

    "MEDIUM NOT PRESENT - TRAY OPEN" on a disc that is sitting in a closed
    drive, and Windows' matching "There is no disk in the drive", mean the
    drive or its connection dropped out. The disc is fine.
    """
    lowered = log_text.lower()
    return "medium not present" in lowered or "there is no disk in the drive" in lowered


# Each drive retry waits twice as long as the one before, up to this.
DRIVE_RETRY_MAX_DELAY_SECONDS = 1800.0
# Once a retry is due, how long to go on waiting for the drive to show the
# disc again before giving up. A job waiting here holds the drive, so it must
# not wait for ever on a disc somebody took out and walked off with.
DRIVE_WAIT_FOR_DISC_SECONDS = 3600.0
DRIVE_POLL_SECONDS = 15.0


def _disc_presence(optical_drive: str | None, disc: dict[str, Any] | None) -> str:
    """
    What the drive holds now, against the disc the rip started with:
    "same", "absent" (no disc, tray open, or the drive itself gone),
    "different", or "unknown" when the drive cannot be asked.
    """
    normalized = (optical_drive or "").strip().upper()
    if not normalized:
        return "unknown"
    try:
        drives = discover_optical_drives()
    except OSError:
        return "unknown"
    if not drives:
        # Not Windows, or enumeration failed outright.
        return "unknown"
    match = next((d for d in drives if str(d.get("drive", "")).upper() == normalized), None)
    if not match or not match.get("has_media"):
        return "absent"
    if not disc:
        return "same"
    same = int(match.get("volume_serial") or 0) == int(disc.get("volume_serial") or 0) and str(
        match.get("volume_label") or ""
    ) == str(disc.get("volume_label") or "")
    return "same" if same else "different"


def _wait_for_disc(
    conn, job_id: str, optical_drive: str | None, disc: dict[str, Any] | None, delay_seconds: float
) -> None:
    """
    Sit out the back-off, then return once the drive shows the same disc.

    A drive reporting the tray open or no disc is waited on -- that is the
    fault being ridden out. A different disc is not: the rip is abandoned
    rather than run against whatever was put in. Cancellable throughout, and
    it keeps the progress row beating so the UI shows a wait, not a dead job.
    """
    started = time.monotonic()
    retry_at = started + delay_seconds
    give_up_at = retry_at + DRIVE_WAIT_FOR_DISC_SECONDS
    next_poll = started
    presence = "unknown"
    where = optical_drive or "the drive"
    while True:
        _ensure_job_still_ripping(conn, job_id)
        now = time.monotonic()
        if now >= next_poll:
            next_poll = now + DRIVE_POLL_SECONDS
            presence = _disc_presence(optical_drive, disc)
            if presence == "different":
                raise RipError(
                    f"The drive lost the disc partway through the rip, and a different disc is now in "
                    f"{where}, so the rip was not retried. Put the original disc back and press Resume."
                )
            if now < retry_at:
                detail = f"The drive lost the disc; trying again in {max(1, round((retry_at - now) / 60))} min"
            else:
                detail = f"Waiting for {where} to show the disc again"
            try:
                upsert_progress(conn, job_id, stage="ripping", kind="waiting", detail=detail)
                conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now_iso(), job_id))
                conn.commit()
            except sqlite3.Error:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
        if now >= retry_at and presence in ("same", "unknown"):
            return
        if now >= give_up_at:
            raise RipError(
                f"The drive lost the disc partway through the rip and {where} has not shown it again for "
                f"{round(DRIVE_WAIT_FOR_DISC_SECONDS / 60)} minutes. Check the drive's cable and power, "
                "reseat the disc, and press Resume."
            )
        time.sleep(min(1.0, DRIVE_POLL_SECONDS))


def _rip_with_retries(
    conn,
    job_id: str,
    output_dir: Path,
    *,
    auto_retries: int = 0,
    drive_retries: int = 0,
    drive_retry_seconds: float = 120.0,
    optical_drive: str | None = None,
    **kwargs,
) -> tuple[str, int]:
    """
    The rip, run again when another attempt is likely to succeed.

    Two budgets, because there are two kinds of failure worth retrying:

    Drive trouble -- the drive could not open the disc, or stopped seeing it
    partway ("MEDIUM NOT PRESENT - TRAY OPEN"). Nothing is wrong with the
    disc, so these are retried `drive_retries` times with a growing wait, for
    as long as the same disc is in the drive or the drive shows none at all.
    One early dropout used to spend the only retry there was, leaving nothing
    for the dropout 27 minutes into the second attempt.

    Anything else that failed partway is started over `auto_retries` times.

    Not retried: a stalled rip (the same unreadable spot will stall it again),
    and failures no second attempt can fix, such as an expired key.
    """
    disc = _disc_identity(optical_drive)
    drive_failures = 0
    other_failures = 0
    while True:
        log_text, exit_code = _run_makemkv_rip_streaming(
            conn=conn, job_id=job_id, output_dir=output_dir, **kwargs
        )
        if exit_code == 0:
            return log_text, exit_code

        could_not_open = (
            _could_not_open_disc(log_text)
            and not _needs_registration(log_text)
            and not any(output_dir.glob("*.mkv"))
        )
        if could_not_open or _drive_lost_the_disc(log_text):
            if drive_failures >= drive_retries:
                return log_text, exit_code
            drive_failures += 1
            delay = min(drive_retry_seconds * 2 ** (drive_failures - 1), DRIVE_RETRY_MAX_DELAY_SECONDS)
            append_job_log(
                conn=conn,
                job_id=job_id,
                level="WARNING",
                message=(
                    ("The drive could not open the disc" if could_not_open else "The drive lost the disc partway through the rip")
                    + f"; trying again in {max(1, round(delay / 60))} min "
                    f"(drive retry {drive_failures} of {drive_retries}). "
                    "The rip starts over, and waits as long as the same disc is in the drive."
                ),
                from_status=None,
                to_status=None,
            )
            conn.commit()
            _clear_stale_rip_output(output_dir)
            _wait_for_disc(conn, job_id, optical_drive, disc, delay)
            continue

        if (
            other_failures >= auto_retries
            or STALL_NOTE in log_text
            or _failure_is_permanent(log_text)
        ):
            return log_text, exit_code
        other_failures += 1
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message=(
                f"The rip failed partway (MakeMKV exit code {exit_code}); starting it again "
                f"automatically (retry {other_failures} of {auto_retries}). "
                "The failed attempt's log is kept next to makemkv.log."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        _clear_stale_rip_output(output_dir)
        _wait_for_drive(conn, job_id, DISC_OPEN_RETRY_DELAY_SECONDS)


# ---- the disc scan: skipped when it buys nothing, reused when still valid

DISC_SCAN_RECORD = "disc_scan.json"


def _disc_info_for_rip(
    conn, cfg: AppConfig, job_id: str, source_spec: str, optical_drive: str | None, log_dir: Path
) -> dict[int, dict[str, Any]] | None:
    """
    What the disc holds, by title. None means the scan was deliberately skipped.

    The scan is not free. MakeMKV opens and analyses the disc for `info`, and
    then does it all again for `mkv` -- twenty seconds each on an ordinary
    disc, but five minutes each on the copy-protected DVDs that make up most
    of a TV collection. So it is skipped where its answer would not change
    anything, and reused where it has already been given.
    """
    job = get_job(conn, job_id) or {}
    # Choosing titles needs the list, so "ask" always scans.
    if cfg.rip_title_selection != "ask" and _separate_scan_is_wasted(job, optical_drive):
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=(
                "Skipping the separate disc scan: this is a single-episode DVD, so every "
                "title is ripped and the longest one becomes the episode."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return None

    disc = _disc_identity(optical_drive)
    reused = _reusable_disc_scan(cfg, log_dir, disc)
    if reused:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message="Reusing the disc scan from the previous attempt: the same disc is still in the drive.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return reused

    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Starting MakeMKV disc-info scan{f' for {optical_drive}' if optical_drive else ''}.",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    disc_info_text, disc_info_by_title = _scan_disc_with_retries(
        conn, cfg, job_id, source_spec, optical_drive
    )
    if disc_info_text:
        disc_info_log = log_dir / "makemkv_disc_info.log"
        disc_info_log.write_text(disc_info_text, encoding="utf-8")
        if _could_not_open_disc(disc_info_text):
            # Ripping "all" next would fail the same way, after another
            # few minutes of the drive grinding.
            raise RipError(_describe_makemkv_failure(disc_info_text, disc_info_log))
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message="Disc-info scan completed.",
            from_status=None,
            to_status=None,
        )
        if disc_info_by_title:
            _remember_disc_scan(cfg, log_dir, disc)
    else:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="Disc-info scan unavailable/timed out; continuing with rip.",
            from_status=None,
            to_status=None,
        )
    conn.commit()
    return disc_info_by_title


def _separate_scan_is_wasted(job: dict[str, Any], optical_drive: str | None) -> bool:
    """
    Whether this job would rip the same thing whatever the scan said.

    A single-episode TV disc where the episode was chosen up front maps its
    longest title to that episode; nothing reads the scan. Limited to DVDs,
    where ripping the few short extras alongside costs megabytes -- on a
    Blu-ray "everything" can be tens of gigabytes, and the scan is quick.
    """
    if str(job.get("media_type") or "tv") != "tv":
        return False
    if str(job.get("disc_scope") or "") != "single_episode" or job.get("episode_range_start") is None:
        return False
    letter = (optical_drive or "").strip().rstrip("\\/")
    if not letter:
        return False
    try:
        return Path(f"{letter}\\VIDEO_TS").is_dir()
    except OSError:
        return False


def _disc_identity(optical_drive: str | None) -> dict[str, Any] | None:
    """The loaded disc's volume serial and label, or None if it cannot be told."""
    normalized = (optical_drive or "").strip().upper()
    if not normalized:
        return None
    try:
        drives = discover_optical_drives()
    except OSError:
        return None
    match = next((d for d in drives if str(d.get("drive", "")).upper() == normalized), None)
    if not match or not match.get("has_media") or not match.get("volume_serial"):
        return None
    return {
        "volume_serial": int(match["volume_serial"]),
        "volume_label": str(match.get("volume_label") or ""),
    }


def _remember_disc_scan(cfg: AppConfig, log_dir: Path, disc: dict[str, Any] | None) -> None:
    if not disc:
        return
    record = dict(disc, min_title_seconds=int(cfg.rip_min_title_seconds))
    try:
        (log_dir / DISC_SCAN_RECORD).write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        pass


def _forget_disc_scan(log_dir: Path) -> None:
    try:
        (log_dir / DISC_SCAN_RECORD).unlink(missing_ok=True)
    except OSError:
        pass


def _reusable_disc_scan(
    cfg: AppConfig, log_dir: Path, disc: dict[str, Any] | None
) -> dict[int, dict[str, Any]] | None:
    """
    The previous attempt's scan, if it still describes the disc in the drive.

    Every Resume used to scan again: 62 scans for 36 discs. The disc is known
    to be the same one by its volume serial and label, and the title numbers
    are only comparable under the same --minlength, so all three must match.
    """
    if not disc:
        return None
    try:
        record = json.loads((log_dir / DISC_SCAN_RECORD).read_text(encoding="utf-8"))
        saved_text = (log_dir / "makemkv_disc_info.log").read_text(encoding="utf-8", errors="replace")
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    expected = dict(disc, min_title_seconds=int(cfg.rip_min_title_seconds))
    if any(record.get(key) != value for key, value in expected.items()):
        return None
    return _parse_makemkv_info_output(saved_text) or None


def _disc_scan_timeout_seconds(cfg: AppConfig, optical_drive: str | None) -> int:
    """
    How long to allow the pre-rip disc scan.

    A DVD scan finishes in seconds. A Blu-ray scan routinely takes one to three
    minutes because MakeMKV has to walk the playlist structure -- the previous
    45s cap meant Blu-ray scans timed out, which silently discarded all title
    metadata and forced a rip-everything fallback on exactly the discs where
    ripping everything is most expensive.
    """
    return int(min(cfg.rip_timeout_seconds, cfg.disc_scan_timeout_seconds))


def _run_makemkv_rip_streaming(
    conn,
    job_id: str,
    makemkv_path: str,
    output_dir: Path,
    log_path: Path,
    source_spec: str,
    timeout_seconds: int,
    title_ids: list[int] | None = None,
    title_alternates: dict[int, list[int]] | None = None,
    min_title_seconds: int = 120,
    stall_timeout_seconds: float = 0.0,
) -> tuple[str, int]:
    makemkv = _resolve_makemkv_cli_path(makemkv_path)
    if not makemkv.exists():
        raise RipError(f"MakeMKV executable not found: {makemkv_path}")

    # One command per selected title, or a single "all" pass when we want the
    # whole disc. --minlength must match the value used for the disc-info scan:
    # MakeMKV renumbers titles after length filtering, so a different value
    # here would make the selected title IDs point at different titles.
    selectors: list[str] = [str(t) for t in title_ids] if title_ids else ["all"]

    start = time.monotonic()
    exit_code = 0

    _archive_attempt_log(log_path)
    with open(log_path, "w", encoding="utf-8") as lf:
        for index, selector in enumerate(selectors, start=1):
            _ensure_job_still_ripping(conn, job_id)
            cmd = [
                str(makemkv),
                "-r",
                "--progress=-same",
                f"--minlength={min_title_seconds}",
                "mkv",
                source_spec,
                selector,
                str(output_dir),
            ]
            log.info("running makemkv", extra={"command": " ".join(cmd)})
            lf.write(f"COMMAND: {' '.join(cmd)}\n\n")
            lf.flush()

            before = {path.name for path in output_dir.glob("*.mkv")}
            exit_code = _stream_one_makemkv_rip(
                conn=conn,
                job_id=job_id,
                cmd=cmd,
                log_file=lf,
                output_dir=output_dir,
                started_at=start,
                timeout_seconds=timeout_seconds,
                title_index=index,
                title_count=len(selectors),
                stall_timeout_seconds=stall_timeout_seconds,
            )
            lf.write(f"\nEXIT_CODE: {exit_code}\n")
            lf.flush()

            # MakeMKV exits 0 even when it saved nothing at all: an unreadable
            # disc produces "0 titles saved, 1 failed" and a clean exit code.
            # Trusting the exit code meant the caller saw success, found no
            # files, and reported a baffling "rip completed but no MKV files
            # were found" instead of the read errors that actually happened --
            # and the alternate-title retry, which keys off failure, could
            # never fire on the very discs it exists for.
            if exit_code == 0 and not _new_outputs(output_dir, before):
                lf.write("\nNOTE: exited 0 but saved no titles; treating as a failure.\n")
                lf.flush()
                exit_code = MAKEMKV_SAVED_NOTHING

            if exit_code != 0:
                exit_code = _retry_title_with_alternates(
                    conn=conn,
                    job_id=job_id,
                    cmd=cmd,
                    log_file=lf,
                    output_dir=output_dir,
                    started_at=start,
                    timeout_seconds=timeout_seconds,
                    title_index=index,
                    title_count=len(selectors),
                    selector=selector,
                    alternates=(title_alternates or {}).get(_selector_title_id(selector), []),
                    keep=before,
                    stall_timeout_seconds=stall_timeout_seconds,
                )
            if exit_code != 0:
                break

    log_text = ""
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    return log_text, exit_code




# MakeMKV has no distinct exit code for "I saved nothing", so we supply one.
MAKEMKV_SAVED_NOTHING = -2
# ...nor for "we stopped it because it was going nowhere".
MAKEMKV_STALLED = -3
# Written to the MakeMKV log when the watchdog stops a rip. The failure
# message and the retry logic both recognise a stall by it.
STALL_NOTE = "NOTE: no progress for"

# Earlier attempts are kept as makemkv.attempt-N.log. The log used to be
# overwritten by every attempt, so by the time anyone asked why a rip had
# failed, the only log left was the one from the attempt that worked.
ATTEMPT_LOGS_KEPT = 5


def _archive_attempt_log(log_path: Path) -> None:
    """Move the previous attempt's log aside instead of overwriting it."""
    try:
        if not log_path.exists() or log_path.stat().st_size == 0:
            return
        pattern = f"{log_path.stem}.attempt-*{log_path.suffix}"
        numbers = []
        for old in log_path.parent.glob(pattern):
            match = re.search(r"\.attempt-(\d+)$", old.stem)
            if match:
                numbers.append((int(match.group(1)), old))
        numbers.sort()
        next_number = numbers[-1][0] + 1 if numbers else 1
        log_path.replace(log_path.with_name(f"{log_path.stem}.attempt-{next_number}{log_path.suffix}"))
        for _, old in numbers[: max(0, len(numbers) + 1 - ATTEMPT_LOGS_KEPT)]:
            old.unlink(missing_ok=True)
    except OSError:
        # Keeping history is a courtesy; it must not stop the rip.
        log.warning("could not archive previous makemkv log", extra={"path": str(log_path)})


def _new_outputs(output_dir: Path, before: set[str]) -> set[str]:
    """Which MKVs appeared since `before` was taken."""
    return {path.name for path in output_dir.glob("*.mkv")} - before


def _selector_title_id(selector: str) -> int:
    try:
        return int(selector)
    except (TypeError, ValueError):
        return -1


def _discard_partial_output(output_dir: Path, keep: set[str]) -> None:
    """
    Remove whatever the failed attempt left behind.

    A rip that dies on a bad sector still leaves a truncated MKV in the output
    directory, and the pipeline picks up every MKV it finds there -- so without
    this the broken half-file would be treated as a ripped title alongside the
    good retry.
    """
    for path in output_dir.glob("*.mkv"):
        if path.name in keep:
            continue
        try:
            path.unlink()
        except OSError:
            log.warning("could not remove partial rip output", extra={"path": str(path)})


def _retry_title_with_alternates(
    conn,
    job_id: str,
    cmd: list[str],
    log_file,
    output_dir: Path,
    started_at: float,
    timeout_seconds: int,
    title_index: int,
    title_count: int,
    selector: str,
    alternates: list[int],
    keep: set[str],
    stall_timeout_seconds: float = 0.0,
) -> int:
    """
    Re-run a failed title against the same-length copies it was chosen over.

    Discs frequently carry the feature more than once, and the copies sit on
    different physical sectors. Selection picks between them on file size,
    which says nothing about whether the disc is readable there -- so when the
    chosen copy hits damaged media, its twin is often perfectly intact. Without
    this the whole job fails on a disc that can in fact be ripped.
    """
    if not alternates:
        return 1

    for alternate in alternates:
        _ensure_job_still_ripping(conn, job_id)
        _discard_partial_output(output_dir, keep)
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message=(
                f"Title {selector} failed to rip; retrying with same-length title "
                f"{alternate}. Discs often carry the feature twice, and the other "
                "copy may sit on undamaged sectors."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()

        retry_cmd = list(cmd)
        retry_cmd[-2] = str(alternate)
        log.info("retrying makemkv with alternate title", extra={"command": " ".join(retry_cmd)})
        log_file.write(f"\nRETRY COMMAND: {' '.join(retry_cmd)}\n\n")
        log_file.flush()

        exit_code = _stream_one_makemkv_rip(
            conn=conn,
            job_id=job_id,
            cmd=retry_cmd,
            log_file=log_file,
            output_dir=output_dir,
            started_at=started_at,
            timeout_seconds=timeout_seconds,
            title_index=title_index,
            title_count=title_count,
            stall_timeout_seconds=stall_timeout_seconds,
        )
        log_file.write(f"\nEXIT_CODE: {exit_code}\n")
        log_file.flush()
        if exit_code == 0 and not _new_outputs(output_dir, keep):
            log_file.write("\nNOTE: alternate exited 0 but saved no titles.\n")
            log_file.flush()
            exit_code = MAKEMKV_SAVED_NOTHING
        if exit_code == 0:
            append_job_log(
                conn=conn,
                job_id=job_id,
                level="INFO",
                message=f"Alternate title {alternate} ripped cleanly.",
                from_status=None,
                to_status=None,
            )
            conn.commit()
            return 0

    _discard_partial_output(output_dir, keep)
    return 1


def _stream_one_makemkv_rip(
    conn,
    job_id: str,
    cmd: list[str],
    log_file,
    output_dir: Path,
    started_at: float,
    timeout_seconds: int,
    title_index: int,
    title_count: int,
    stall_timeout_seconds: float = 0.0,
) -> int:
    """
    Run one MakeMKV command, teeing its robot output to the log while turning
    it into structured progress.

    MakeMKV reports exact progress on stdout (PRGV) along with the name of the
    operation it is performing (PRGC). Reading it is both more accurate and
    more responsive than the previous approach of measuring the output
    directory's size every 15 seconds.

    Output is read on a helper thread so this loop wakes once a second whether
    or not MakeMKV has anything to say. Reading it inline meant a silent
    MakeMKV blocked the loop, and with it the cancel check, the overall
    timeout and the stall watchdog -- all of which matter most exactly when
    MakeMKV has gone quiet.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise RipError(f"Failed to execute MakeMKV: {exc}") from exc

    assert proc.stdout is not None
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        try:
            for raw in proc.stdout:
                lines.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    operation = ""
    fraction = 0.0
    next_flush = 0.0
    last_size_mb = 0.0
    last_size_at = time.monotonic()
    rate_mb_s: float | None = None
    # The stall clock. Before anything is written, MakeMKV's own progress is
    # the only sign of life; once the file is growing, only growth counts --
    # a drive grinding on a bad sector still nudges the progress counter every
    # few minutes while writing nothing at all.
    last_advance_at = time.monotonic()
    advance_fraction = 0.0
    stalled = False

    try:
        while True:
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                line = ""
            if line is None:
                break
            if line:
                log_file.write(line)

            now = time.monotonic()
            if now - started_at > timeout_seconds:
                proc.kill()
                raise RipError(f"MakeMKV timed out after {timeout_seconds}s.")

            event = parse_progress_line(line) if line else None
            if event is not None:
                if event.kind == "current_op" and event.text:
                    operation = event.text
                elif event.kind == "values":
                    computed = overall_fraction(event)
                    if computed is not None:
                        fraction = computed

            # Throttle: MakeMKV emits progress many times a second, and every
            # write here is a database commit competing with the UI's polling.
            if now < next_flush:
                continue
            next_flush = now + 1.0
            log_file.flush()

            if not _job_is_still_ripping(conn, job_id):
                proc.kill()
                raise RipError(f"Rip cancelled or no longer active for job {job_id}.")

            size_mb = _output_size_mb(output_dir)
            elapsed_since = max(0.001, now - last_size_at)
            if size_mb > last_size_mb:
                rate_mb_s = (size_mb - last_size_mb) / elapsed_since
                last_size_mb = size_mb
                last_size_at = now
                last_advance_at = now
            elif last_size_mb <= 0 and fraction != advance_fraction:
                advance_fraction = fraction
                last_advance_at = now

            if stall_timeout_seconds > 0 and now - last_advance_at > stall_timeout_seconds:
                log_file.write(
                    f"\n{STALL_NOTE} {int(now - last_advance_at)}s "
                    f"({last_size_mb:,.0f} MB written); MakeMKV was stopped.\n"
                )
                log_file.flush()
                proc.kill()
                stalled = True
                break

            elapsed = now - started_at
            eta_seconds = None
            if fraction > 0.01:
                eta_seconds = max(0.0, elapsed * (1.0 - fraction) / fraction)

            detail = operation or "Ripping"
            if title_count > 1:
                detail = f"{detail} (title {title_index} of {title_count})"
            if size_mb > 0:
                detail = f"{detail} - {size_mb:,.0f} MB written"

            # Progress is reported against MakeMKV's own scale, and spread
            # across however many titles this rip covers.
            per_title = 1.0 / max(1, title_count)
            overall = ((title_index - 1) + fraction) * per_title

            # Progress is telemetry for the UI, and telemetry must never be
            # able to abort the work it is reporting on. A second job entering
            # its mapping stage holds the write lock long enough for this
            # once-a-second commit to exceed the busy timeout, and the raised
            # OperationalError killed a rip that was twenty minutes in and
            # perfectly healthy -- leaving MakeMKV orphaned and the job stuck
            # in `ripping`. Losing a heartbeat costs a stale progress bar for
            # one second, which is not a reason to lose the rip.
            try:
                upsert_progress(
                    conn,
                    job_id,
                    stage="ripping",
                    kind="ripping",
                    current_units=round(overall * PROGRESS_MAX, 2),
                    total_units=float(PROGRESS_MAX),
                    unit="ticks",
                    rate_per_second=rate_mb_s,
                    eta_seconds=eta_seconds,
                    detail=detail,
                    title_index=title_index,
                    title_count=title_count,
                )
                conn.execute(
                    "UPDATE jobs SET updated_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), job_id),
                )
                conn.commit()
            except sqlite3.Error as exc:
                log.warning(
                    "could not record rip progress; continuing",
                    extra={"job_id": job_id, "error": str(exc)},
                )
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
    finally:
        # Every exit above either saw MakeMKV close its output or killed it,
        # so the reader is about to finish; wait for it before closing the
        # pipe underneath it.
        reader.join(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()

    exit_code = int(proc.wait() or 0)
    return MAKEMKV_STALLED if stalled else exit_code


def _output_size_mb(output_dir: Path) -> float:
    total_bytes = 0
    try:
        entries = list(output_dir.glob("*"))
    except OSError:
        return 0.0
    for entry in entries:
        try:
            total_bytes += int(entry.stat().st_size)
        except OSError:
            continue
    return total_bytes / (1024 * 1024)


def _describe_makemkv_failure(log_text: str, log_path: Path) -> str:
    """
    Turn a MakeMKV failure into something the user can act on.

    "MakeMKV failed with non-zero exit code" tells nobody anything. The robot
    log almost always says what actually went wrong, and for the most common
    case -- pointing at the wrong drive -- it even lists which drive holds a
    disc.
    """
    lowered = log_text.lower()

    if "version is too old" in lowered or "temporary key has expired" in lowered:
        return (
            "MakeMKV cannot rip because its beta key expired or the installed version is too old. "
            f"Update MakeMKV or enter a valid registration key, then retry. See log: {log_path}"
        )

    if _needs_registration(log_text):
        return (
            "MakeMKV needs registering before it will open Blu-rays: it has no registration key and "
            "no evaluation period running. Open MakeMKV and either accept the evaluation it offers or "
            "enter a key under Help > Register, then retry. The drive and the disc are fine. "
            f"See log: {log_path}"
        )

    stall = re.search(re.escape(STALL_NOTE.lower()) + r" (\d+)s \(([\d,]+) mb written\)", lowered)
    if stall:
        minutes = max(1, round(int(stall.group(1)) / 60))
        read_errors = lowered.count("medium error") + lowered.count("status_device_data_error")
        cause = (
            f"MakeMKV logged {read_errors} read errors, so the disc has a spot this drive cannot read"
            if read_errors
            else "MakeMKV reported no read errors, so the drive itself may have stopped responding"
        )
        return (
            f"The rip made no progress for {minutes} minutes and was stopped after writing "
            f"{stall.group(2)} MB. {cause}. Clean the disc, wiping from the centre straight "
            "outward, and retry; if it stops at the same point again, try another drive or have "
            f"the disc resurfaced. See log: {log_path}"
        )

    if _drive_lost_the_disc(log_text) and "failed to open disc" not in lowered:
        return (
            "The drive stopped seeing the disc partway through the rip (it reported the tray open "
            "or no disc). That is the drive or its connection, not the disc: check the USB cable and "
            f"power, try another port, and retry. See log: {log_path}"
        )

    if "failed to open disc" in lowered:
        loaded = _drives_with_media_from_log(log_text)
        if loaded:
            where = ", ".join(f"{letter} ({label or 'unlabelled'})" for letter, label in loaded)
            return (
                "MakeMKV could not open the disc in the selected drive. "
                f"A disc is loaded in {where} -- select that drive and try again. "
                f"See log: {log_path}"
            )
        return (
            "MakeMKV could not open the disc. Check that a disc is loaded, readable, and "
            f"fully spun up, then retry. See log: {log_path}"
        )

    if "no such file or directory" in lowered or "access denied" in lowered:
        return (
            "MakeMKV could not write to the staging folder. Check the staging path and "
            f"available disk space. See log: {log_path}"
        )

    # Matches both "hash check" and the far more common "Read Error" wording.
    # Requiring "hash check" meant a disc with eleven documented read errors
    # fell through to the generic message and told the user nothing.
    read_errors = re.search(r"encountered (\d+) errors of type '([^']+)'", lowered)
    if read_errors or "uncorrectable" in lowered or "status_device_data_error" in lowered:
        count = f"{read_errors.group(1)} " if read_errors else ""
        return (
            f"MakeMKV hit {count}unreadable sector(s) on this disc. Clean it with a "
            "lint-free cloth, wiping from the centre straight outward rather than in "
            "circles, and retry. If it persists, try the other drive -- drives differ "
            f"in how well they read worn media. See log: {log_path}"
        )

    if "titles saved" in lowered and "0 titles saved" in lowered:
        return (
            "MakeMKV finished without saving anything. The disc may be damaged, "
            f"copy-protected in a way this version cannot handle, or empty. See log: {log_path}"
        )

    return f"MakeMKV failed with non-zero exit code. See log: {log_path}"


def _drives_with_media_from_log(log_text: str) -> list[tuple[str, str]]:
    """
    Pull "this drive has a disc" out of MakeMKV's DRV: lines.

    Format: DRV:index,visible,enabled,flags,"drive name","disc label","letter"
    A drive with no disc reports an empty label and drive letter.
    """
    found: list[tuple[str, str]] = []
    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line.startswith("DRV:"):
            continue
        try:
            row = next(csv.reader(StringIO(line.partition(":")[2])))
        except (StopIteration, csv.Error):
            continue
        if len(row) < 7:
            continue
        label = str(row[5]).strip()
        letter = str(row[6]).strip()
        if letter and label:
            found.append((letter, label))
    return found


def _probe_makemkv_local_status(makemkv: Path) -> dict[str, Any]:
    probe_root = Path.home()
    if not probe_root.exists():
        probe_root = Path.cwd()
    cmd = [str(makemkv), "-r", "info", f"file:{probe_root}"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "issue": "probe_failed",
            "details": ["MakeMKV readiness probe timed out."],
            "build_version": None,
        }
    except OSError as exc:
        return {
            "issue": "probe_failed",
            "details": [f"MakeMKV readiness probe failed: {exc}"],
            "build_version": None,
        }

    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    lowered = combined.lower()
    version_match = re.search(r"MakeMKV v([0-9.]+)", combined)
    details: list[str] = []
    if proc.returncode not in (0, 10):
        details.append(f"Local MakeMKV probe exited with code {proc.returncode}.")
    if "version is too old" in lowered or "temporary key has expired" in lowered:
        return {
            "issue": "expired",
            "details": details,
            "build_version": version_match.group(1) if version_match else None,
        }
    return {
        "issue": None,
        "details": details,
        "build_version": version_match.group(1) if version_match else None,
    }


def _fetch_makemkv_beta_key_expiry() -> dict[str, Any] | None:
    request = urllib.request.Request(
        MAKEMKV_BETA_KEY_URL,
        headers={"User-Agent": "Auto-Ripper/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None

    parsed = _parse_beta_expiry_date(payload)
    if parsed is None:
        return None

    today = datetime.now(timezone.utc).date()
    return {
        "beta_key_expires_at": datetime.combine(parsed, datetime.min.time(), tzinfo=timezone.utc).isoformat(),
        "days_until_expiry": (parsed - today).days,
    }


def _parse_beta_expiry_date(payload: str) -> date | None:
    end_of_month = re.search(
        r"valid until end of ([A-Za-z]+)\s+(\d{4})",
        payload,
        flags=re.IGNORECASE,
    )
    if end_of_month:
        month_name = end_of_month.group(1)
        year = int(end_of_month.group(2))
        month = _month_name_to_number(month_name)
        if month is None:
            return None
        day = calendar.monthrange(year, month)[1]
        return date(year, month, day)

    exact_day = re.search(
        r"valid until ([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})",
        payload,
        flags=re.IGNORECASE,
    )
    if exact_day:
        month = _month_name_to_number(exact_day.group(1))
        if month is None:
            return None
        return date(int(exact_day.group(3)), month, int(exact_day.group(2)))
    return None


def _month_name_to_number(value: str) -> int | None:
    normalized = value.strip().lower()
    for idx, month_name in enumerate(calendar.month_name):
        if month_name and month_name.lower() == normalized:
            return idx
    return None


def _ensure_job_still_ripping(conn, job_id: str) -> None:
    if not _job_is_still_ripping(conn, job_id):
        raise RipError(f"Rip cancelled or no longer active for job {job_id}.")


def _job_is_still_ripping(conn, job_id: str) -> bool:
    """
    Whether the job still wants this rip, as far as we can tell.

    A database we cannot read is not a cancellation. Treating it as one would
    abort a healthy rip over a transient lock, so an unreadable database means
    "carry on" -- a real cancellation is still there to be seen a second later.
    """
    try:
        job = get_job(conn, job_id)
    except sqlite3.Error as exc:
        log.warning(
            "could not check job status; assuming the rip should continue",
            extra={"job_id": job_id, "error": str(exc)},
        )
        return True
    if not job:
        return False
    return str(job.get("status")) == "ripping"


def _read_makemkv_disc_info(
    makemkv_path: str,
    source_spec: str,
    timeout_seconds: int,
    min_title_seconds: int = 120,
) -> tuple[str, dict[int, dict[str, Any]]]:
    makemkv = _resolve_makemkv_cli_path(makemkv_path)
    if not makemkv.exists():
        return "", {}
    # --minlength must match the value the rip uses. MakeMKV numbers titles
    # after length filtering, so scanning with one value and ripping with
    # another would make the selected title IDs refer to different titles.
    cmd = [str(makemkv), "-r", f"--minlength={min_title_seconds}", "info", source_spec]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "", {}
    if proc.returncode != 0:
        # A failed scan is not the same as a disc with no titles. Returning
        # empty text lets the caller log it as "scan unavailable" rather than
        # silently deciding the disc has nothing worth ripping.
        return "", {}
    output = (
        f"COMMAND: {' '.join(cmd)}\n"
        f"EXIT_CODE: {proc.returncode}\n\n"
        f"STDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n"
    )
    parsed = _parse_makemkv_info_output(proc.stdout or "")
    return output, parsed


def _resolve_makemkv_cli_path(makemkv_path: str) -> Path:
    """
    Resolve to a CLI-capable MakeMKV binary.
    Users often configure makemkv.exe (GUI), but ripping requires makemkvcon(.exe).
    """
    configured = Path(makemkv_path)
    if configured.exists():
        name = configured.name.lower()
        if name.startswith("makemkvcon"):
            return configured
        parent = configured.parent
        for candidate in ("makemkvcon64.exe", "makemkvcon.exe"):
            cpath = parent / candidate
            if cpath.exists():
                return cpath
        return configured

    # Last-resort sibling search from the configured parent even if configured file is missing.
    parent = configured.parent
    for candidate in ("makemkvcon64.exe", "makemkvcon.exe", "makemkv.exe"):
        cpath = parent / candidate
        if cpath.exists():
            return cpath
    return configured


def _build_makemkv_source_spec(optical_drive: str | None, disc_index: int) -> str:
    normalized = (optical_drive or "").strip().rstrip("\\/")
    if normalized:
        return f"dev:{normalized}"
    return f"disc:{disc_index}"


def _ensure_drive_available(conn, job_id: str, optical_drive: str | None) -> None:
    """
    Refuse to start a rip that cannot possibly work.

    Checks two things: that no other job is already ripping from this drive,
    and that the drive actually has a disc in it. Without the second check a
    job aimed at an empty drive runs a full disc scan, falls back to ripping
    every title, and then dies on MakeMKV's opaque "Failed to open disc"
    (exit 11) a minute later.
    """
    normalized = (optical_drive or "").strip().upper()
    if not normalized:
        return
    conflict = conn.execute(
        """
        SELECT id
        FROM jobs
        WHERE id != ? AND status = 'ripping' AND UPPER(COALESCE(optical_drive, '')) = ?
        LIMIT 1
        """,
        (job_id, normalized),
    ).fetchone()
    if conflict:
        raise RipError(f"Optical drive {normalized} is already being used by job {conflict['id']}.")

    drives = discover_optical_drives()
    if not drives:
        # Could not enumerate drives (non-Windows, or the API failed). Let
        # MakeMKV be the judge rather than blocking a rip that might work.
        return

    match = next((d for d in drives if str(d.get("drive", "")).upper() == normalized), None)
    if match is None:
        known = ", ".join(str(d.get("drive")) for d in drives)
        raise RipError(
            f"Optical drive {normalized} was not found. Detected drives: {known or 'none'}."
        )
    if not match.get("has_media"):
        raise RipError(_no_disc_message(normalized, drives))


def _no_disc_message(normalized: str, drives: list[dict[str, Any]]) -> str:
    """Explain that the drive is empty, and say where the disc actually is."""
    loaded = [d for d in drives if d.get("has_media") and str(d.get("drive", "")).upper() != normalized]
    if not loaded:
        return f"No disc detected in {normalized}. Insert a disc and start the job again."
    where = ", ".join(
        f"{d.get('drive')} ({d.get('volume_label') or 'unlabelled'})" for d in loaded
    )
    return (
        f"No disc detected in {normalized}, but one is loaded in {where}. "
        "Select that drive and start the job again."
    )


def _clear_stale_rip_output(rip_output_dir: Path) -> int:
    removed = 0
    if not rip_output_dir.exists():
        return removed
    for path in rip_output_dir.iterdir():
        if not path.is_file():
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            raise RipError(f"Could not clear stale rip output file {path}: {exc}") from exc
    return removed


def _run_mock_rip(rip_output_dir: Path) -> list[Path]:
    mock_files: list[Path] = []
    for index in (1, 2):
        path = rip_output_dir / f"title_t{index:02d}.mkv"
        path.write_bytes(b"mock-mkv-placeholder")
        mock_files.append(path)
    return mock_files


# How far a ripped file's length may stray from the length the disc scan gave
# that title number. ffprobe and MakeMKV round differently, so a few seconds
# is noise; minutes are not.
SCAN_DURATION_TOLERANCE = 0.05
SCAN_DURATION_MIN_SLACK_SECONDS = 10.0


def _titles_not_matching_the_scan(titles, disc_info_by_title: dict[int, dict[str, Any]]) -> list[str]:
    """
    Ripped files whose length differs from what the scan said that title was.

    MakeMKV enumerates the disc again when it rips, and names output by its own
    numbering at that moment. When read errors hide a title the second time,
    every number after it shifts: on a single-episode disc, title 0 was the
    24-minute episode in the scan and a 3-minute extra in the rip, and MakeMKV
    still reported success. Comparing per title number -- not against any
    length on the disc, as _durations_match_the_disc does -- is what catches
    a file that is a real title, just the wrong one.
    """
    if not disc_info_by_title:
        return []
    expected = {c.title_id: c.duration_seconds for c in build_title_candidates(disc_info_by_title)}
    problems: list[str] = []
    for title in titles:
        want = expected.get(int(title.title_id))
        actual = float(getattr(title, "duration_seconds", 0) or 0)
        if not want or want <= 0 or actual <= 0:
            continue
        if abs(actual - want) > max(SCAN_DURATION_MIN_SLACK_SECONDS, want * SCAN_DURATION_TOLERANCE):
            problems.append(
                f"title {title.title_id} should be {_format_length(want)} but the file is {_format_length(actual)}"
            )
    return problems


def _format_length(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 60}:{total % 60:02d}"


def _build_title_metadata(
    ffprobe_path: str,
    mkv_files: list[Path],
    mock: bool,
    disc_info_by_title: dict[int, dict[str, Any]],
) -> list[RipTitleMetadata]:
    rows: list[RipTitleMetadata] = []
    for idx, mkv_file in enumerate(sorted(mkv_files), start=1):
        title_id = _extract_title_id(mkv_file.stem, idx)
        if mock:
            duration_seconds = 1200.0 + (idx * 60.0)
            chapter_count = 8
            raw = {"source": "mock", "index": idx}
        else:
            probe = _ffprobe_file(ffprobe_path, mkv_file)
            duration_seconds = probe.get("duration_seconds")
            chapter_count = probe.get("chapter_count")
            raw = probe
            if title_id in disc_info_by_title:
                raw["makemkv_info"] = disc_info_by_title[title_id]
                raw["menu_name"] = disc_info_by_title[title_id].get("display_name")

        rows.append(
            RipTitleMetadata(
                title_id=title_id,
                duration_seconds=duration_seconds,
                chapter_count=chapter_count,
                source_file=str(mkv_file),
                raw_metadata=raw,
            )
        )
    return rows


def _extract_title_id(stem: str, fallback: int) -> int:
    # MakeMKV names output "<disc title>_tNN", and the disc title can contain
    # digits of its own: "Harry Potter and the Deathly Hallows Part 2_t00"
    # matched the loose pattern below at "t 2", so the 167-minute title 0 was
    # checked against title 2's 130 minutes and a good rip was thrown away.
    # The suffix is authoritative; the loose pattern is for older names.
    suffix = re.search(r"_t(\d{1,3})$", stem)
    if suffix:
        return int(suffix.group(1))
    match = re.search(r"(?i)(?:title|t)[_\- ]?(\d{1,3})", stem)
    if match:
        return int(match.group(1))
    return fallback


def _ffprobe_file(ffprobe_path: str, file_path: Path) -> dict[str, Any]:
    ffprobe = Path(ffprobe_path)
    if not ffprobe.exists():
        return {"error": f"ffprobe not found: {ffprobe_path}"}

    cmd = [
        str(ffprobe),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_chapters",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}

    if proc.returncode != 0:
        return {
            "error": "ffprobe_failed",
            "exit_code": proc.returncode,
            "stderr": proc.stderr.strip(),
        }

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {"error": "ffprobe_json_parse_failed"}

    duration_val = None
    fmt = payload.get("format")
    if isinstance(fmt, dict):
        dur = fmt.get("duration")
        if dur is not None:
            try:
                duration_val = float(dur)
            except (TypeError, ValueError):
                duration_val = None

    chapters = payload.get("chapters")
    chapter_count = len(chapters) if isinstance(chapters, list) else None

    return {
        "duration_seconds": duration_val,
        "chapter_count": chapter_count,
        "ffprobe_raw": payload,
    }


def _persist_rip_titles(conn, job_id: str, titles: list[RipTitleMetadata]) -> None:
    conn.execute("DELETE FROM rip_titles WHERE job_id = ?", (job_id,))
    for title in titles:
        conn.execute(
            """
            INSERT INTO rip_titles (
                job_id,
                title_id,
                duration_seconds,
                chapter_count,
                source_file,
                raw_metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                title.title_id,
                title.duration_seconds,
                title.chapter_count,
                title.source_file,
                json.dumps(title.raw_metadata, ensure_ascii=True),
            ),
        )


# SINFO:<title>,<stream>,20,<flags>,"16:9" -- a video stream's display shape.
_SINFO_ASPECT_RATIO = re.compile(r'^SINFO:(\d+),\d+,20,\d+,"([^"]*)"')


def _parse_makemkv_info_output(stdout: str) -> dict[int, dict[str, Any]]:
    """
    Parse MakeMKV `info` output and extract per-title metadata, including a best-effort display name.
    """
    per_title: dict[int, dict[str, Any]] = {}
    aspect_by_title: dict[int, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        aspect = _SINFO_ASPECT_RATIO.match(line)
        if aspect:
            # Only video streams carry an aspect ratio; the first is the picture.
            aspect_by_title.setdefault(int(aspect.group(1)), aspect.group(2).strip())
            continue
        if not line.startswith("TINFO:"):
            continue
        # Parse CSV-like line robustly (quoted values, commas inside quotes).
        try:
            row = next(csv.reader(StringIO(line)))
        except Exception:
            continue
        if len(row) < 4:
            continue
        try:
            title_id = int(row[0].split(":", 1)[1])
            code = int(row[1])
        except (IndexError, ValueError):
            continue
        value = row[3].strip() if len(row) > 3 else ""
        entry = per_title.setdefault(title_id, {"fields": {}})
        entry["fields"][str(code)] = value

    # Best-effort human label extraction from known/common fields
    for title_id, entry in per_title.items():
        fields = entry.get("fields", {})
        candidates = [
            fields.get("27"),  # often filename-like
            fields.get("26"),  # language/name variant
            fields.get("16"),  # stream description-ish in some discs
            fields.get("2"),   # generic text field fallback
        ]
        display = next((c for c in candidates if isinstance(c, str) and c.strip()), None)
        if display:
            entry["display_name"] = display.strip()
        if aspect_by_title.get(title_id):
            entry["aspect_ratio"] = aspect_by_title[title_id]
    return per_title
