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
from typing import Any, Callable

from . import rescue
from .config import AppConfig
from .makemkv import (
    MIN_FEATURE_VERSION_MINUTES,
    disc_kind_from_info,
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
from .notify import EVENT_NEEDS_ATTENTION, send_notification
from .tmdb import TmdbError, identify_job_with_tmdb, job_movie_runtime_minutes, lookup_movie_runtime_minutes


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


# The file every disc of its kind has, whose date is when the disc was made.
DISC_DATED_FILES = ("VIDEO_TS/VIDEO_TS.IFO", "BDMV/index.bdmv")
FIRST_DVD_YEAR = 1996


def disc_authored_year(optical_drive: str | None) -> int | None:
    """
    The year the disc in the drive was made, or None.

    A disc's files carry the date it was mastered, and a film cannot be newer
    than the disc it is on: "DESCENDANTS" made in June 2015 is the Disney film
    of that summer and cannot be a sequel from 2017. Dates outside the life of
    the format are a mastering tool's default, not a date, and are ignored.
    """
    letter = str(optical_drive or "").strip().rstrip("\/")
    if not letter:
        return None
    for name in DISC_DATED_FILES:
        try:
            year = datetime.fromtimestamp((Path(letter + "/") / name).stat().st_mtime).year
        except (OSError, OverflowError, ValueError):
            continue
        if FIRST_DVD_YEAR <= year <= date.today().year:
            return year
        return None
    return None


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
        rip_log_text, disc_info_by_title = _rip_disc(
            conn, cfg, job_id, optical_drive, disc_index, job_root, rip_output_dir, log_dir, makemkv_log_path
        )
        log_already_written = True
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
    if not mock:
        _settle_rescue_image(conn, cfg, job_id, job_root, log_dir, rip_log_text, titles)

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



def _rip_from_source(
    conn,
    cfg: AppConfig,
    job_id: str,
    source_spec: str,
    optical_drive: str | None,
    rip_output_dir: Path,
    log_dir: Path,
    makemkv_log_path: Path,
    *,
    image_disc: dict[str, Any] | None = None,
    from_image: bool = False,
) -> tuple[str, dict[int, dict[str, Any]]]:
    """
    Scan, choose titles and rip, from the drive or from a rescue image.

    From an image the drive plays no part: nothing waits on it, nothing is
    retried on its account, and the disc is known by what the image's map
    recorded rather than by what the drive says now.
    """
    _ensure_drive_available(conn, job_id, optical_drive, need_media=not from_image)
    if not from_image:
        # Ripping from the drive again means the disc is back in it. A rip from
        # an image says nothing about what the drive holds now.
        conn.execute("UPDATE jobs SET disc_released_at = NULL WHERE id = ?", (job_id,))
        conn.commit()
    disc = image_disc if from_image else _disc_identity(optical_drive)
    kept = _begin_finished_titles(log_dir, rip_output_dir, disc, cfg.rip_min_title_seconds)
    if kept:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=(
                f"Keeping {len(kept)} title(s) an earlier attempt finished ripping from this disc "
                f"({', '.join(sorted(kept))}); only the rest will be ripped."
            ),
            from_status=None,
            to_status=None,
        )
    removed = _clear_stale_rip_output(rip_output_dir, keep=kept)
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
    scanned = _disc_info_for_rip(
        conn, cfg, job_id, source_spec, optical_drive, log_dir, from_image=from_image
    )
    if scanned is None:
        # The scan was skipped on purpose; "everything" is the plan, not a
        # fallback worth a warning.
        disc_info_by_title: dict[int, dict[str, Any]] = {}
        selection, title_alternates = None, {}
    elif not scanned and not from_image and cfg.rescue_mode == "auto":
        # Scans that could not read the disc are the drive trouble rescue
        # imaging is for. Ripping every title blind from the same
        # drive first costs up to another hour before it fails too.
        raise RipError(SCAN_FAILED_FOR_RESCUE)
    else:
        disc_info_by_title = scanned
        selection, title_alternates = _plan_title_selection(conn, cfg, job_id, disc_info_by_title)
    confirm_film_after_scan(conn, cfg, job_id, disc_info_by_title, selection)
    _ensure_space_for_rip(conn, cfg, job_id, disc_info_by_title, selection)

    _ensure_job_still_ripping(conn, job_id)
    where = " from the disc image" if from_image else (f" from {optical_drive}" if optical_drive else "")
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message=f"Starting MakeMKV rip{where} to {rip_output_dir}",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    drive_retries = cfg.rip_drive_retries
    if from_image:
        drive_retries = 0
    elif cfg.rescue_mode == "auto":
        # One more go at the drive, then the image; not eight spaced-out ones.
        drive_retries = min(drive_retries, 1)
    rip_log_text, exit_code = _rip_with_retries(
        conn=conn,
        job_id=job_id,
        auto_retries=0 if from_image else cfg.rip_auto_retries,
        drive_retries=drive_retries,
        drive_retry_seconds=cfg.rip_drive_retry_minutes * 60.0,
        optical_drive=None if from_image else optical_drive,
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
    if exit_code != 0:
        raise RipError(_describe_makemkv_failure(rip_log_text, makemkv_log_path))
    return rip_log_text, disc_info_by_title


# ---- rescue imaging: rip from a resumable copy of the disc (rescue.py)

RESCUE_DIR = "rescue"
SCAN_FAILED_FOR_RESCUE = "MakeMKV could not scan the disc from the drive"
RESCUE_IMAGE = "disc.iso"
RESCUE_MAP = "disc.map.json"
# A Blu-ray is copied as its files, into this folder, instead of as an image.
RESCUE_FOLDER = "disc"
# What MakeMKV's own backup writes beside the files, and will not open a
# folder of them without.
DISC_ATTRIBUTES = "discatt.dat"
# Left in the rescue folder by a rip that used the image, for the step that
# decides whether the image is deleted or kept.
RESCUE_RIPPED_FLAG = "ripped-from-image"
# The largest DVD is 8.5 GB. Anything bigger is a Blu-ray, whose image
# MakeMKV will not open: those are copied as files (`_rescue_bluray`).
RESCUE_MAX_DISC_BYTES = 9_400_000_000
# Below this share of the disc read, the image is not ripped: too much of the
# film would be missing. Resume goes on reading from where it stopped.
RESCUE_MIN_GOOD_FRACTION = 0.99
RESCUE_DISC_SETTLE_SECONDS = 20.0


def _rescue_copy(rescue_dir: Path) -> Path:
    """The copy of the disc a job holds: the folder of a Blu-ray's files, or a DVD's image."""
    folder = rescue_dir / RESCUE_FOLDER
    return folder if folder.is_dir() else rescue_dir / RESCUE_IMAGE


def _rescue_started(rescue_dir: Path) -> bool:
    return (rescue_dir / RESCUE_MAP).is_file() and _rescue_copy(rescue_dir).exists()


def _path_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(entry.stat().st_size for entry in path.rglob("*") if entry.is_file())


def _remove_rescue_copy(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def _rescue_might_help(message: str, log_dir: Path) -> bool:
    """
    Whether a failed rip from the drive is the kind rescue imaging is for.

    Not a cancelled job, a full staging folder, a drive in use or an empty
    drive, and not a failure a second read cannot cure, such as an expired key.
    Everything else from MakeMKV on a disc that is in the drive is a read
    problem of one sort or another.
    """
    lowered = message.lower()
    if any(
        phrase in lowered
        for phrase in (
            "cancelled or no longer active",
            "not enough space",
            "already being used",
            "no disc detected",
            "was not found",
            "different disc",
        )
    ):
        return False
    logs = ""
    for name in ("makemkv.log", "makemkv_disc_info.log"):
        try:
            logs += (log_dir / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return not _failure_is_permanent(message + logs)


def _rip_disc(
    conn,
    cfg: AppConfig,
    job_id: str,
    optical_drive: str | None,
    disc_index: int,
    job_root: Path,
    rip_output_dir: Path,
    log_dir: Path,
    makemkv_log_path: Path,
) -> tuple[str, dict[int, dict[str, Any]]]:
    """
    The rip, from the drive or -- depending on rescue_mode -- from an image.

    "auto" tries the drive first and turns to the image when that fails on the
    drive or the disc. Once an image has been started for a job, later
    attempts go straight back to it: that is where the progress is.
    """
    source_spec = _build_makemkv_source_spec(optical_drive, disc_index)
    rescue_dir = job_root / RESCUE_DIR
    mode = cfg.rescue_mode
    if mode != "off" and not _rescue_started(rescue_dir):
        _adopt_kept_image(conn, cfg, job_id, optical_drive, rescue_dir, log_dir)
    image_first = mode == "always" or (mode == "auto" and _rescue_started(rescue_dir))
    drive_error: RipError | None = None
    if not image_first:
        try:
            return _rip_from_source(
                conn, cfg, job_id, source_spec, optical_drive, rip_output_dir, log_dir, makemkv_log_path
            )
        except RipError as exc:
            if mode != "auto" or not _rescue_might_help(str(exc), log_dir):
                raise
            drive_error = exc

    kind = _disc_kind_for_rescue(log_dir, rescue_dir, optical_drive)
    strategy = RESCUE_STRATEGIES.get(kind or DEFAULT_RESCUE_KIND)
    if strategy is None and drive_error is not None:
        # Dumbo, a Blu-ray, lost its drive two minutes in and then sat for an
        # hour waiting to be imaged, which could not have helped it.
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="INFO",
            message=(
                f"Rescue imaging has no way to help with a {DISC_KIND_NAMES.get(kind, kind)} yet, "
                "so the job stops here instead of waiting on one."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        raise drive_error
    source = (
        strategy(conn, cfg, job_id, optical_drive, rescue_dir, after_failure=drive_error) if strategy else None
    )
    if source is None:
        if drive_error is not None:
            raise drive_error
        return _rip_from_source(
            conn, cfg, job_id, source_spec, optical_drive, rip_output_dir, log_dir, makemkv_log_path
        )
    result = _rip_from_source(
        conn,
        cfg,
        job_id,
        source.spec,
        optical_drive,
        rip_output_dir,
        log_dir,
        makemkv_log_path,
        image_disc=source.disc,
        from_image=True,
    )
    # What becomes of the image -- as large as the disc -- is decided once the
    # ripped titles are known: `_settle_rescue_image`.
    try:
        (rescue_dir / RESCUE_RIPPED_FLAG).write_text("", encoding="utf-8")
    except OSError:
        pass
    return result


@dataclass(frozen=True)
class RescueSource:
    """A copy of a disc that MakeMKV can be pointed at in place of the drive."""

    spec: str  # MakeMKV's source argument, e.g. "iso:<path to disc.iso>"
    disc: dict[str, Any] | None  # the disc it was made from, as `_disc_identity` gives it


def _rescue_dvd(
    conn,
    cfg: AppConfig,
    job_id: str,
    optical_drive: str | None,
    rescue_dir: Path,
    *,
    after_failure: RipError | None = None,
) -> RescueSource | None:
    made = _make_rescue_image(conn, cfg, job_id, optical_drive, rescue_dir, after_failure=after_failure)
    if made is None:
        return None
    image_path, image_disc = made
    return RescueSource(spec=f"iso:{image_path}", disc=image_disc)


def _rescue_bluray(
    conn,
    cfg: AppConfig,
    job_id: str,
    optical_drive: str | None,
    rescue_dir: Path,
    *,
    after_failure: RipError | None = None,
) -> RescueSource | None:
    """
    Copy a Blu-ray's files into a folder MakeMKV can rip from.

    MakeMKV will not open a sector image of a Blu-ray, with or without the
    drive (Dumbo, 2026-12-06). It opens a folder of the disc's files -- still
    encrypted, exactly as they are on the disc -- when the `discatt.dat` its
    own backup writes is beside them. So the files are copied with the
    resumable engine, through the filesystem, and MakeMKV's backup is run only
    for the fifteen seconds it takes to write that one small file. Its backup
    is not the copy: a dropout 71 minutes in cost it the whole film.

    Nothing is decrypted here; MakeMKV does that when it rips the folder.
    """
    letter = (optical_drive or "").strip().rstrip("\\/").upper()
    if not letter or platform.system().lower() != "windows":
        return None
    folder = rescue_dir / RESCUE_FOLDER
    map_path = rescue_dir / RESCUE_MAP
    # Fetched before the copy and kept outside it until the copy is known to
    # be of this disc; the folder is emptied when it turns out not to be.
    fetched = rescue_dir / DISC_ATTRIBUTES
    in_place = folder / DISC_ATTRIBUTES
    disc = _disc_identity(optical_drive)

    def note(level: str, message: str) -> None:
        append_job_log(conn=conn, job_id=job_id, level=level, message=message, from_status=None, to_status=None)
        conn.commit()

    saved = rescue.load_state(map_path) if folder.is_dir() else None
    if saved and not (saved.get("disc") or {}).get("files"):
        saved = None
    if saved and saved["map"].complete and saved["map"].count(rescue.BAD) == 0 and in_place.is_file():
        saved_disc = saved.get("disc") or {}
        if disc is None or rescue.same_disc(saved_disc, dict(disc, total_sectors=saved_disc.get("total_sectors"))):
            note("INFO", "Using the complete copy of the disc an earlier attempt made; the drive is not needed.")
            return RescueSource(spec=f"file:{folder}", disc=_image_disc_identity(saved_disc))

    if after_failure is not None:
        note(
            "WARNING",
            f"The rip from the drive failed ({str(after_failure)[:300]}). Switching to a rescue copy: "
            "the disc's files are copied to this computer a sector at a time, keeping what reads, and "
            "ripped from that copy.",
        )
    try:
        device = _open_rescue_device(
            conn, job_id, letter, optical_drive, disc, opener=lambda drive: rescue.WindowsDiscFiles(drive + "\\")
        )
    except OSError:
        return None
    try:
        if not any(path.upper().startswith("BDMV/") for path, _ in device.layout.files):
            # Not a Blu-ray after all; nothing here knows how to rescue it.
            return None
        total_bytes = device.total_sectors() * rescue.SECTOR_BYTES
        resuming = bool(saved) and rescue.same_disc(
            saved.get("disc"),
            dict(disc or {}, total_sectors=device.total_sectors(), files=device.layout.to_list()),
        )
        have_bytes = saved["map"].count(rescue.GOOD) * rescue.SECTOR_BYTES if resuming else 0
        _ensure_space_for_image(cfg, total_bytes, new_image=not resuming)
        if not resuming:
            in_place.unlink(missing_ok=True)
            fetched.unlink(missing_ok=True)
        have_attributes = in_place.is_file() or fetched.is_file()
        if not have_attributes:
            have_attributes = _fetch_disc_attributes(conn, cfg, job_id, letter, fetched)
            if not have_attributes:
                note(
                    "WARNING",
                    "MakeMKV could not open the disc to read what it needs to rip a copy of it. Copying the "
                    "disc anyway; MakeMKV is asked again once the copy is made.",
                )
        if resuming:
            note(
                "INFO",
                f"Resuming the copy of the disc: {have_bytes / 1e9:.2f} of {total_bytes / 1e9:.2f} GB "
                "was read by earlier attempts and is kept.",
            )
        else:
            note("INFO", f"Copying the disc's files ({total_bytes / 1e9:.2f} GB) to {folder}.")
        result = _run_rescue(
            conn, cfg, job_id, device, folder, map_path, optical_drive, disc, layout=device.layout
        )
    finally:
        device.close()

    made = _rescue_outcome(note, result, folder, map_path)
    if not in_place.is_file():
        if not fetched.is_file() and not _fetch_disc_attributes(conn, cfg, job_id, letter, fetched):
            raise RipError(
                "The disc was copied, but MakeMKV could not open the disc itself, which it must do once "
                "before it can rip the copy. The copy is kept. Take the disc out, put it back in, and "
                "press Resume: only that step is repeated."
            )
        shutil.move(str(fetched), str(in_place))
    return RescueSource(spec=f"file:{folder}", disc=made[1])


# How long MakeMKV's backup is given to write discatt.dat. It appeared fifteen
# seconds in on the disc this was worked out on.
DISC_ATTRIBUTES_TIMEOUT_SECONDS = 300.0


def _makemkv_disc_number(drive_list: str, letter: str) -> int | None:
    """
    MakeMKV's number for the drive with this letter, from its DRV: lines
    (DRV:index,visible,enabled,flags,"drive name","disc label","letter").
    `backup` takes only that number; it refuses `dev:`.
    """
    wanted = letter.strip().rstrip("\\/").upper()
    for raw_line in drive_list.splitlines():
        line = raw_line.strip()
        if not line.startswith("DRV:"):
            continue
        try:
            row = next(csv.reader(StringIO(line.partition(":")[2])))
        except (StopIteration, csv.Error):
            continue
        if len(row) >= 7 and str(row[6]).strip().rstrip("\\/").upper() == wanted:
            try:
                return int(row[0])
            except ValueError:
                return None
    return None


def _fetch_disc_attributes(conn, cfg: AppConfig, job_id: str, letter: str, destination: Path) -> bool:
    """
    Have MakeMKV write the disc's `discatt.dat` to destination.

    It is the first thing `makemkvcon backup` writes, long before any stream,
    so the backup is stopped as soon as the file is there and everything else
    it started on is thrown away. Best effort: False when MakeMKV could not
    open the disc. Cancelling the job still stops it.
    """
    makemkv = _resolve_makemkv_cli_path(cfg.makemkv_path)
    if not makemkv.exists():
        return False
    scratch = destination.parent / "attributes.tmp"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _write_rescue_progress(conn, job_id, {"phase": "MakeMKV is opening the disc"})
    proc = None
    try:
        listing = subprocess.run(
            [str(makemkv), "-r", "--cache=1", "info", "disc:9999"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
            creationflags=creationflags,
        )
        number = _makemkv_disc_number(listing.stdout or "", letter)
        if number is None:
            return False
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        proc = subprocess.Popen(
            [str(makemkv), "-r", "backup", f"disc:{number}", str(scratch)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        written = scratch / DISC_ATTRIBUTES
        deadline = time.monotonic() + DISC_ATTRIBUTES_TIMEOUT_SECONDS
        last_size = -1
        while time.monotonic() < deadline:
            _ensure_job_still_ripping(conn, job_id)
            _write_rescue_progress(conn, job_id, {"phase": "MakeMKV is opening the disc"})
            try:
                size = written.stat().st_size
            except OSError:
                size = 0
            # The same size twice running: MakeMKV has finished writing it.
            if size > 0 and size == last_size:
                break
            last_size = size
            if proc.poll() is not None and size == 0:
                return False
            time.sleep(1.0)
        else:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(written, destination)
        return destination.stat().st_size > 0
    except OSError:
        return False
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# The one place that says how each kind of disc is rescued. A strategy takes
# (conn, cfg, job_id, optical_drive, rescue_dir, *, after_failure) and returns
# a RescueSource, or None when it does not apply and the ordinary rip should
# stand. A kind with no entry is not rescued at all, and says so at once
# instead of waiting an hour on a copy that could not help.
RESCUE_STRATEGIES: dict[str, Callable[..., RescueSource | None]] = {"dvd": _rescue_dvd, "bluray": _rescue_bluray}
# What a disc is taken for when nothing has said: the DVD strategy turns away
# a disc too large to be one.
DEFAULT_RESCUE_KIND = "dvd"
DISC_KIND_NAMES = {"dvd": "DVD", "bluray": "Blu-ray"}


def _disc_kind_on_drive(optical_drive: str | None) -> str | None:
    """The kind of disc in the drive, from the folders at its root."""
    letter = (optical_drive or "").strip().rstrip("\\/")
    if not letter:
        return None
    try:
        if Path(f"{letter}\\BDMV").is_dir():
            return "bluray"
        if Path(f"{letter}\\VIDEO_TS").is_dir():
            return "dvd"
    except OSError:
        pass
    return None


def _disc_kind_for_rescue(log_dir: Path, rescue_dir: Path, optical_drive: str | None) -> str | None:
    """
    The kind of disc being rescued: from the copy already started, else from
    the scan this job saved, else -- "always" copies before any scan -- from
    the disc itself.
    """
    if (rescue_dir / RESCUE_FOLDER).is_dir() and (rescue_dir / RESCUE_MAP).is_file():
        return "bluray"
    return _scanned_disc_kind(log_dir) or _disc_kind_on_drive(optical_drive)


def _scanned_disc_kind(log_dir: Path) -> str | None:
    """
    The kind of disc, from the scan this job saved. Read from the log rather
    than the drive because it is asked when the drive has just lost the disc.
    """
    try:
        text = (log_dir / "makemkv_disc_info.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return disc_kind_from_info(text)


def _settle_rescue_image(
    conn,
    cfg: AppConfig,
    job_id: str,
    job_root: Path,
    log_dir: Path,
    rip_log_text: str,
    titles: list[RipTitleMetadata],
) -> None:
    """
    After a rip from an image: delete the image, or keep it if the rip has
    holes in it that another read of the disc might fill.

    Brother Bear 2 ripped with three stretches of the film missing, the image
    was deleted as finished with, and the only way to do better was another
    hour of imaging from nothing. Never allowed to fail the job.
    """
    rescue_dir = job_root / RESCUE_DIR
    image_path = _rescue_copy(rescue_dir)
    flag = rescue_dir / RESCUE_RIPPED_FLAG
    if not flag.is_file() or not image_path.exists():
        return
    try:
        flag.unlink()
    except OSError:
        pass
    try:
        gaps = _rip_gaps(image_path, log_dir, rip_log_text, titles)
    except Exception:  # noqa: BLE001 - a description must never fail the rip
        log.exception("could not work out what the rip lost", extra={"job_id": job_id})
        gaps = None
    try:
        if not gaps:
            _remove_rescue_copy(image_path)
            (rescue_dir / rescue.KEEP_MARKER).unlink(missing_ok=True)
            (log_dir / rescue.GAPS_RECORD).unlink(missing_ok=True)
            return
        image_bytes = _path_bytes(image_path)
        message = (
            f"{gaps['summary']} The disc image is kept ({image_bytes / 1e9:.1f} GB in {rescue_dir}) so the "
            "missing parts can be filled in: clean the disc, or put it in another drive, and start it again "
            "-- only what is missing is read, and the file on the NAS is replaced if more of it comes out. "
            "Deleting this job, or clearing its staged files, frees the image."
        )
        record = dict(gaps, image_bytes=image_bytes, job_id=job_id)
        (rescue_dir / rescue.KEEP_MARKER).write_text(json.dumps(record, indent=1), encoding="utf-8")
        (log_dir / rescue.GAPS_RECORD).write_text(json.dumps(record, indent=1), encoding="utf-8")
        append_job_log(conn=conn, job_id=job_id, level="WARNING", message=message, from_status=None, to_status=None)
        conn.commit()
    except (OSError, sqlite3.Error):
        log.exception("could not settle the rescue image", extra={"job_id": job_id})


def _rip_gaps(
    image_path: Path, log_dir: Path, rip_log_text: str, titles: list[RipTitleMetadata]
) -> dict[str, Any] | None:
    """What the rip lost to unread sectors: a summary and the spots, or None."""
    text = rip_log_text or ""
    if "MSG:4004" not in text:
        try:
            text = (log_dir / "makemkv.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    spots = rescue.corrupt_spots(text)
    if not spots:
        return None
    lost_bytes = sum(end - start for _, start, end in spots)
    times: list[float | None] = [None] * len(spots)
    ripped_bytes = 0
    for title in titles:
        try:
            ripped_bytes += Path(title.source_file).stat().st_size
        except OSError:
            pass
    ripped_seconds = sum(float(title.duration_seconds or 0) for title in titles)
    lengths = [rescue.lost_seconds(end - start, ripped_seconds, ripped_bytes) for _, start, end in spots]
    if len(titles) == 1:
        try:
            title_bytes = ripped_bytes
            files = rescue.image_files(image_path)
            times = [rescue.spot_seconds(spot, files, titles[0].duration_seconds, title_bytes) for spot in spots]
        except Exception:  # noqa: BLE001 - the time is a nicety
            times = [None] * len(spots)
    what = "The film" if len(titles) == 1 else "What was ripped"
    summary = (
        f"{what} has {len(spots)} gap(s) where the disc could not be read "
        f"({max(lost_bytes / 1048576.0, 0.1):.1f} MB in all)"
    )
    known = [seconds for seconds in times if seconds is not None]
    if known and len(known) == len(times):
        minutes = sorted({int(seconds // 60) for seconds in known})
        summary += ", roughly " + _join_words([str(m) for m in minutes]) + " min in"
    else:
        summary += ", in " + _join_words(sorted({re.split(r"[\\/]", name)[-1] for name, _, _ in spots}))
    summary += _gap_lengths_text(lengths)
    return {
        "summary": summary,
        "spots": [
            {
                "file": name,
                "start": start,
                "end": end,
                "seconds": None if seconds is None else round(seconds),
                "lost_seconds": None if length is None else round(length, 2),
            }
            for (name, start, end), seconds, length in zip(spots, times, lengths)
        ],
    }


def _gap_lengths_text(lengths: list[float | None]) -> str:
    """
    How long the gaps are, which is what decides whether they matter: a skip
    of a fifth of a second and a missing minute are both "a gap".
    """
    known = [length for length in lengths if length is not None]
    if not known or len(known) != len(lengths):
        return "; how much playing time is missing could not be worked out."
    longest = max(known)
    if longest < 1.0:
        each = "it is" if len(known) == 1 else "each is"
        return f"; {each} well under a second of playing time (the longest about {longest:.1f} s), a brief skip."
    amount = f"{longest:.0f} seconds" if longest < 90 else f"{longest / 60:.1f} minutes"
    if len(known) == 1:
        return f"; about {amount} of playing time is missing."
    total = sum(known)
    total_text = f"{total:.0f} seconds" if total < 90 else f"{total / 60:.1f} minutes"
    return f"; the longest is about {amount} of playing time, and about {total_text} is missing in all."


def _join_words(words: list[str]) -> str:
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def _adopt_kept_image(
    conn, cfg: AppConfig, job_id: str, optical_drive: str | None, rescue_dir: Path, log_dir: Path
) -> None:
    """
    Take over the image an earlier job kept for the disc now in the drive.

    A job that finished with gaps is done and cannot be resumed; the disc
    coming back, cleaned or in another drive, starts a new job. That job
    carries on from the earlier image instead of reading 8 GB again for the
    sake of 1 MB. Best effort: any trouble and the job images from nothing.
    """
    try:
        markers = [
            marker
            for marker in (Path(cfg.staging_root) / "jobs").glob(f"*/{RESCUE_DIR}/{rescue.KEEP_MARKER}")
            if marker.parent != rescue_dir
        ]
        if not markers:
            return
        disc = _disc_identity(optical_drive)
        if not disc:
            return
        for marker in markers:
            kept_dir = marker.parent
            saved = rescue.load_state(kept_dir / RESCUE_MAP)
            kept_copy = _rescue_copy(kept_dir)
            if not saved or not kept_copy.exists():
                continue
            kept_disc = saved.get("disc") or {}
            if int(kept_disc.get("volume_serial") or 0) != disc["volume_serial"]:
                continue
            if str(kept_disc.get("volume_label") or "").strip() != disc["volume_label"].strip():
                continue
            rescue_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(kept_copy), str(rescue_dir / kept_copy.name))
            shutil.move(str(kept_dir / RESCUE_MAP), str(rescue_dir / RESCUE_MAP))
            marker.unlink(missing_ok=True)
            earlier_job = kept_dir.parent.name
            (log_dir / rescue.REPLACES_RECORD).write_text(
                json.dumps({"job_id": earlier_job, "good_sectors": saved["map"].count(rescue.GOOD)}),
                encoding="utf-8",
            )
            missing = saved["map"].total_sectors - saved["map"].count(rescue.GOOD)
            append_job_log(
                conn=conn,
                job_id=job_id,
                level="INFO",
                message=(
                    f"This disc was ripped before (job {earlier_job[:8]}) with gaps, and its image was kept. "
                    f"Carrying on from that image: only the {_megabytes_text(missing)} still missing is read."
                ),
                from_status=None,
                to_status=None,
            )
            conn.commit()
            return
    except (OSError, sqlite3.Error, ValueError, KeyError):
        log.exception("could not take over a kept rescue image", extra={"job_id": job_id})


def _make_rescue_image(
    conn,
    cfg: AppConfig,
    job_id: str,
    optical_drive: str | None,
    rescue_dir: Path,
    *,
    after_failure: RipError | None = None,
) -> tuple[Path, dict[str, Any] | None] | None:
    """
    Read the disc into an image, resuming an earlier one. Returns the image
    and the disc it was made from, or None when rescue imaging does not apply
    here (no drive letter, not Windows, not a DVD) and the ordinary rip should
    stand.
    """
    letter = (optical_drive or "").strip().rstrip("\\/").upper()
    if not letter or platform.system().lower() != "windows":
        return None
    image_path = rescue_dir / RESCUE_IMAGE
    map_path = rescue_dir / RESCUE_MAP
    disc = _disc_identity(optical_drive)

    def note(level: str, message: str) -> None:
        append_job_log(conn=conn, job_id=job_id, level=level, message=message, from_status=None, to_status=None)
        conn.commit()

    saved = rescue.load_state(map_path) if image_path.is_file() else None
    if saved and saved["map"].complete and saved["map"].count(rescue.BAD) == 0:
        saved_disc = saved.get("disc") or {}
        if disc is None or rescue.same_disc(saved_disc, dict(disc, total_sectors=saved_disc.get("total_sectors"))):
            note("INFO", "Using the complete disc image an earlier attempt made; the drive is not needed.")
            return image_path, _image_disc_identity(saved_disc)

    if after_failure is not None:
        note(
            "WARNING",
            f"The rip from the drive failed ({str(after_failure)[:300]}). Switching to rescue imaging: "
            "the disc is copied to a file sector by sector, keeping what reads, and ripped from that copy.",
        )
    try:
        device = _open_rescue_device(conn, job_id, letter, optical_drive, disc)
    except OSError:
        return None
    try:
        total_bytes = device.total_sectors() * rescue.SECTOR_BYTES
        if total_bytes > RESCUE_MAX_DISC_BYTES:
            note(
                "INFO",
                f"Rescue imaging is for DVDs only so far and this disc is {total_bytes / 1e9:.1f} GB; "
                "ripping it from the drive as usual.",
            )
            return None
        resuming = bool(saved) and rescue.same_disc(
            saved.get("disc"), dict(disc or {}, total_sectors=device.total_sectors())
        )
        have_bytes = saved["map"].count(rescue.GOOD) * rescue.SECTOR_BYTES if resuming else 0
        _ensure_space_for_image(cfg, total_bytes, new_image=not resuming)
        if resuming:
            note(
                "INFO",
                f"Resuming the disc image: {have_bytes / 1e9:.2f} of {total_bytes / 1e9:.2f} GB "
                "was read by earlier attempts and is kept.",
            )
        else:
            note("INFO", f"Reading the disc into an image ({total_bytes / 1e9:.2f} GB) at {image_path}.")
        result = _run_rescue(conn, cfg, job_id, device, image_path, map_path, optical_drive, disc)
    finally:
        device.close()
    return _rescue_outcome(note, result, image_path, map_path)


def _rescue_outcome(note, result, image_path: Path, map_path: Path) -> tuple[Path, dict[str, Any] | None]:
    """
    Say how the copy went, and refuse to rip one with too much missing.
    Returns the copy and the disc it was made from.
    """
    missing = result.bad_sectors + result.unsettled_sectors
    summary = (
        f"{result.good_fraction * 100:.3f}% of the disc read; {missing} sector(s) "
        f"({missing * rescue.SECTOR_BYTES / 1048576:.1f} MB) not read"
        + (f", {result.unsettled_sectors} of them not yet tried to the end" if result.unsettled_sectors else "")
        + f"; {result.dropouts} drive dropout(s); {result.seconds / 60:.0f} min of reading in all."
    )
    if result.good_fraction < RESCUE_MIN_GOOD_FRACTION:
        raise RipError(
            f"The disc image is not complete enough to rip: {summary} Press Resume to go on from here -- "
            "what has been read is kept, and the unreadable parts are tried again. The same disc in a "
            "different drive continues the same image."
        )
    saved = rescue.load_state(map_path) or {}
    note("WARNING" if missing else "INFO", f"Disc image finished: {summary}{_where_the_gaps_are(image_path, saved)}")
    return image_path, _image_disc_identity(saved.get("disc") or {})


def _where_the_gaps_are(image_path: Path, saved: dict[str, Any]) -> str:
    """
    A sentence naming the files the unread sectors fall in, or "".

    "320 sectors not read" says nothing about whether the film survived.
    "VIDEO_TS/VTS_06_1.VOB" does: the film is the title set with the gigabyte
    files, and a few megabytes missing from anything else is an extra.
    """
    rescue_map = saved.get("map")
    if rescue_map is None:
        return ""
    gaps = [(start, length) for start, length, status in rescue_map.ranges() if status != rescue.GOOD]
    if not gaps:
        return ""
    try:
        copied_files = (saved.get("disc") or {}).get("files")
        files = rescue.FileLayout(copied_files).spans() if copied_files else rescue.image_files(image_path)
        lost = rescue.files_missing_sectors(files, gaps)
    except Exception:  # noqa: BLE001 - a description must never fail the rip
        return ""
    if not lost:
        return " The unread sectors are not in any file on the disc."
    megabyte = 1048576.0
    named = ", ".join(
        f"{path} ({count * rescue.SECTOR_BYTES / megabyte:.1f} MB)" for path, count in lost[:6]
    )
    more = f", and {len(lost) - 6} more" if len(lost) > 6 else ""
    return f" The unread sectors are in: {named}{more}."


def _image_disc_identity(saved_disc: dict[str, Any]) -> dict[str, Any] | None:
    """The same shape `_disc_identity` gives, from what the image's map recorded."""
    if not saved_disc.get("volume_serial"):
        return None
    return {
        "volume_serial": int(saved_disc["volume_serial"]),
        "volume_label": str(saved_disc.get("volume_label") or ""),
    }


def _ensure_space_for_image(cfg: AppConfig, total_bytes: int, *, new_image: bool) -> None:
    try:
        free_bytes = shutil.disk_usage(cfg.staging_root).free
    except OSError:
        return
    # The image, unless it is already there, and a rip that can be as large.
    required = total_bytes * (2 if new_image else 1)
    if free_bytes < required:
        raise RipError(
            f"Not enough space in {cfg.staging_root} for a rescue image: it needs about "
            f"{required / (1024 ** 3):.1f} GB and {free_bytes / (1024 ** 3):.1f} GB is free. Free some space "
            "(completed jobs can be cleared from the sidebar) and start the job again."
        )


# How long a drive that has shown no disc at all since the job began is given
# to show one before the job stops and says so.
NEVER_SEEN_WAIT_SECONDS = 300.0


def _open_rescue_device(
    conn, job_id: str, letter: str, optical_drive: str | None, disc: dict[str, Any] | None, opener=None
):
    """
    Open the raw drive, waiting out a drive that is not showing the disc.

    A disc that was being read and dropped out is worth an hour's patience:
    drives come back. A drive that never showed the disc in the first place
    (``disc`` is None: Windows had no volume to name) is a disc that did not
    seat or spin up, and waiting does not fix that -- Descendants 3 sat for an
    hour "waiting for D: to show the disc again" having never been seen, and
    only then told anyone. That case gets five minutes and a plain message.
    """
    while True:
        try:
            device = (opener or rescue.WindowsDiscDevice)(letter)
            device.total_sectors()
            return device
        except rescue.DeviceGone:
            if disc is None:
                _wait_for_disc(
                    conn,
                    job_id,
                    optical_drive,
                    disc,
                    RESCUE_DISC_SETTLE_SECONDS,
                    give_up_seconds=NEVER_SEEN_WAIT_SECONDS,
                    never_seen=True,
                )
                continue
            _wait_for_disc(conn, job_id, optical_drive, disc, RESCUE_DISC_SETTLE_SECONDS)
        except rescue.ReadError as exc:
            raise RipError(f"Could not open {letter} to image the disc: {exc}") from exc


# How long MakeMKV is given to open the disc when all that is wanted of it is
# the side effect: a drive that has authenticated once hands over protected
# sectors to anyone until the disc is next ejected or dropped.
UNLOCK_TIMEOUT_SECONDS = 600


def unlock_drive_with_makemkv(
    cfg: AppConfig,
    optical_drive: str | None,
    released=None,
    should_continue=None,
) -> bool:
    """
    Have MakeMKV open the disc so that the drive releases protected sectors.

    A DVD drive refuses raw reads of scrambled sectors -- Windows reports "the
    read failed because the sector is encrypted" -- until a player has
    authenticated with it. MakeMKV does that as part of opening a disc, and
    the drive then stays unlocked. Nothing is decrypted here: the image holds
    the sectors as they are on the disc, and MakeMKV decrypts them when it
    rips the image, exactly as it would from the drive.

    `released` says whether the drive has let go yet. Authentication is the
    first thing MakeMKV does and the title scan after it can take minutes on a
    bad drive, so MakeMKV is stopped as soon as `released()` is true.
    """
    makemkv = _resolve_makemkv_cli_path(cfg.makemkv_path)
    if not makemkv.exists():
        return False
    cmd = [
        str(makemkv),
        "-r",
        f"--minlength={cfg.rip_min_title_seconds}",
        "info",
        _build_makemkv_source_spec(optical_drive, 0),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return False
    deadline = time.monotonic() + UNLOCK_TIMEOUT_SECONDS
    try:
        while proc.poll() is None and time.monotonic() < deadline:
            if should_continue is not None and not should_continue():
                return False
            if released is not None and released():
                return True
            time.sleep(2.0)
        return bool(released()) if released is not None else proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()


def _run_rescue(
    conn,
    cfg: AppConfig,
    job_id: str,
    device,
    image_path: Path,
    map_path: Path,
    optical_drive: str | None,
    disc: dict[str, Any] | None,
    layout=None,
):
    """
    Run the copy on a worker thread while this one keeps the job alive.

    A read from a failing drive can block for minutes. The database connection
    belongs to this thread, so this is where the heartbeat is written, the job
    is checked for cancellation, and a lost disc is waited for; the worker
    only reads sectors and says what it needs.
    """
    latest: dict[str, Any] = {}
    cancel = threading.Event()
    wants_disc = threading.Event()
    disc_back = threading.Event()
    wants_unlock_note = threading.Event()
    outcome: dict[str, Any] = {}

    def wait_for_disc() -> None:
        disc_back.clear()
        wants_disc.set()
        while not disc_back.wait(0.5):
            if cancel.is_set():
                raise rescue.RescueCancelled()
        if cancel.is_set():
            raise rescue.RescueCancelled()

    def unlock(released) -> None:
        # MakeMKV runs here, on the worker; only the note for the log crosses.
        wants_unlock_note.set()
        unlock_drive_with_makemkv(cfg, optical_drive, released, lambda: not cancel.is_set())

    def work() -> None:
        try:
            outcome["result"] = rescue.rescue_disc(
                device,
                image_path,
                map_path,
                disc=disc,
                options=rescue.RescueOptions(
                    retry_passes=cfg.rescue_retry_passes,
                    settle_budget_seconds=cfg.rescue_settle_minutes * 60.0,
                ),
                should_continue=lambda: not cancel.is_set(),
                on_progress=latest.update,
                wait_for_disc=wait_for_disc,
                unlock=unlock,
                layout=layout,
            )
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting thread
            outcome["error"] = exc

    worker = threading.Thread(target=work, name="rescue-image", daemon=True)
    worker.start()
    try:
        while worker.is_alive():
            worker.join(1.0)
            if wants_disc.is_set():
                wants_disc.clear()
                append_job_log(
                    conn=conn,
                    job_id=job_id,
                    level="WARNING",
                    message=(
                        "The drive lost the disc while imaging it. Waiting for it to come back; "
                        "everything read so far is kept and the copy carries on from the same place."
                    ),
                    from_status=None,
                    to_status=None,
                )
                conn.commit()
                _wait_for_disc(conn, job_id, optical_drive, disc, RESCUE_DISC_SETTLE_SECONDS)
                disc_back.set()
                continue
            _ensure_job_still_ripping(conn, job_id)
            if wants_unlock_note.is_set():
                wants_unlock_note.clear()
                latest["phase"] = "unlocking the drive"
                append_job_log(
                    conn=conn,
                    job_id=job_id,
                    level="INFO",
                    message=(
                        "The drive is refusing copy-protected sectors, as it does until a player has opened "
                        "the disc. Having MakeMKV open it, then carrying on with the copy."
                    ),
                    from_status=None,
                    to_status=None,
                )
                conn.commit()
            _write_rescue_progress(conn, job_id, latest)
    except BaseException:
        cancel.set()
        disc_back.set()
        # Give it a moment to save the map; a read stuck in the drive is left
        # behind rather than waited on.
        worker.join(15.0)
        raise
    error = outcome.get("error")
    if isinstance(error, rescue.RescueCancelled):
        raise RipError(f"Rip cancelled or no longer active for job {job_id}.")
    if isinstance(error, rescue.RescueLocked):
        raise RipError(
            "The drive would not release the disc's copy-protected sectors, even after MakeMKV opened the "
            "disc, so it could not be imaged. What was read is kept. Reseat the disc and press Resume."
        )
    if isinstance(error, (rescue.ReadError, rescue.DeviceGone, OSError)):
        raise RipError(f"Imaging the disc failed: {error}. Press Resume to carry on from where it stopped.")
    if error is not None:
        raise error
    return outcome["result"]


def _megabytes_text(sectors: int) -> str:
    megabytes = sectors * rescue.SECTOR_BYTES / 1048576.0
    return f"{megabytes:.0f} MB" if megabytes >= 10 else f"{max(megabytes, 0.1):.1f} MB"


def _rescue_progress_detail(snapshot: dict[str, Any]) -> str:
    """
    One line for the job screen about where the imaging has got to.

    Written from this thread every second, not only when a read comes back: a
    read of a damaged block can sit in the drive for six minutes, and the time
    left has to keep counting down through it.
    """
    phase = str(snapshot.get("phase") or "starting")
    total = int(snapshot.get("total_sectors") or 0)
    if not total:
        return f"Imaging the disc: {phase}"
    good = int(snapshot.get("good_sectors") or 0)
    held_back = int(snapshot.get("bad_sectors") or 0) + int(snapshot.get("suspect_sectors") or 0)
    dropouts = int(snapshot.get("dropouts") or 0)
    dropped = f" The drive has dropped out {dropouts} time(s) and been waited for." if dropouts else ""
    if phase in ("copying", "unlocking the drive", "done"):
        detail = f"Imaging the disc: {phase}, {_percent_read(good, total)} read."
        if held_back:
            detail += f" {_megabytes_text(held_back)} would not read and will be tried again at the end."
        return detail + dropped
    unread = total - good
    detail = (
        f"Disc image {_percent_read(good, total)} read. Going back over {_megabytes_text(unread)} "
        f"the drive struggles with ({phase}); one try can take several minutes."
    )
    deadline = snapshot.get("settle_deadline")
    if deadline is not None:
        minutes = max(0.0, float(deadline) - time.monotonic()) / 60.0
        after = (
            "the rip starts from the image"
            if good / total >= RESCUE_MIN_GOOD_FRACTION
            else "it stops, and Resume carries on"
        )
        if minutes >= 1:
            detail += f" If they still will not read, {after} in about {minutes:.0f} min."
        else:
            detail += f" Time is up on these: {after} once the read in hand returns."
    return detail + dropped


def _percent_read(good: int, total: int) -> str:
    # Never "100%" while something is missing.
    percent = 100.0 * good / total
    if good < total and percent > 99.99:
        percent = 99.99
    return f"{percent:.2f}%"


def _write_rescue_progress(conn, job_id: str, latest: dict[str, Any]) -> None:
    """The heartbeat for the imaging phase. Never allowed to fail the copy."""
    snapshot = dict(latest)
    megabyte = 1048576.0
    total = float(snapshot.get("total_sectors") or 0) * rescue.SECTOR_BYTES / megabyte
    good = float(snapshot.get("good_sectors") or 0) * rescue.SECTOR_BYTES / megabyte
    detail = _rescue_progress_detail(snapshot)
    rate = snapshot.get("bytes_per_second")
    try:
        upsert_progress(
            conn,
            job_id,
            stage="ripping",
            kind="rescue",
            current_units=good if total else None,
            total_units=total or None,
            unit="mb",
            rate_per_second=(float(rate) / megabyte) if rate else None,
            eta_seconds=snapshot.get("eta_seconds"),
            detail=detail,
        )
        conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (now_iso(), job_id))
        conn.commit()
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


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

    # A rip refused for failing to save part of the disc leaves the titles it
    # did save behind. Resume must rip again, not adopt them.
    if PARTIAL_SAVE_NOTE in log_text:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message="Not recovering the last rip: MakeMKV failed to save part of the disc. Ripping it again.",
            from_status=None,
            to_status=None,
        )
        conn.commit()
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
                "planned title(s) present. The missing ones will be ripped."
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
    if not disc_info_by_title:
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
    chosen = _resolve_version_choice(conn, cfg, job, candidates, disc_info_by_title)
    if chosen is not None:
        return chosen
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


FILM_CHOICE_OFFERED = "Still not sure which film this is"


def confirm_film_after_scan(
    conn,
    cfg: AppConfig,
    job_id: str,
    disc_info_by_title: dict[int, dict[str, Any]],
    selection: list[int] | None,
) -> None:
    """
    Look the film up again now that the scan has given its length.

    The lookup made as the job started had only the disc label, and a label
    like "DESCENDANTS" fits ten films. The length settles most of those, and
    the scan reports it half a minute into the job -- it used to go unused
    until the whole disc had been ripped. Only when the length does not settle
    it is a person called over, while the disc is still ripping.

    Best effort, like the first lookup: nothing here may stop the rip.
    """
    try:
        job = get_job(conn, job_id) or {}
        if str(job.get("media_type") or "tv") != "movie" or str(job.get("movie_mode") or "single") != "single":
            return
        settled = conn.execute(
            """
            SELECT 1 FROM job_selected_media WHERE job_id = ?
            UNION ALL
            SELECT 1 FROM job_logs WHERE job_id = ? AND message LIKE ?
            LIMIT 1
            """,
            (job_id, job_id, FILM_CHOICE_OFFERED + "%"),
        ).fetchone()
        if settled:
            return
        looked = conn.execute("SELECT 1 FROM tmdb_candidates WHERE job_id = ? LIMIT 1", (job_id,)).fetchone()
        if not looked:
            # The first lookup could not reach TMDB; the identify stage will.
            return
        minutes = _scanned_feature_minutes(disc_info_by_title, selection)
        unsure = True
        if minutes:
            try:
                unsure = bool(
                    identify_job_with_tmdb(conn, cfg, job_id, runtime_minutes=minutes, before_rip=True).get(
                        "needs_review"
                    )
                )
            except (TmdbError, OSError):
                unsure = True
        if not unsure:
            return
        append_job_log(
            conn,
            job_id,
            "INFO",
            f"{FILM_CHOICE_OFFERED}"
            + (f" with its length ({minutes:.0f} min) known" if minutes else "")
            + ". It can be chosen now, while the disc rips; the rip does not wait for it.",
            None,
            None,
        )
        conn.commit()
        send_notification(
            cfg,
            EVENT_NEEDS_ATTENTION,
            "Auto-Ripper needs you",
            f"{job.get('disc_label') or 'Disc'}: confirm which movie this is. It is ripping meanwhile.",
            job=job,
        )
    except Exception:  # noqa: BLE001 - deliberately swallowing
        log.exception("could not look the film up after the scan", extra={"job_id": job_id})


def _scanned_feature_minutes(
    disc_info_by_title: dict[int, dict[str, Any]],
    selection: list[int] | None,
) -> float | None:
    """
    The length of the film, when the scan leaves no doubt which title it is.

    Only a rip of exactly one title says so. Several titles are several cuts,
    a double feature or a rip of everything, and the length of any one of them
    is not the length of "the film".
    """
    if not selection or len(selection) != 1:
        return None
    for candidate in build_title_candidates(disc_info_by_title or {}):
        if candidate.title_id == selection[0] and candidate.duration_seconds > 0:
            return candidate.duration_seconds / 60.0
    return None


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
        return _short_film_by_runtime(conn, cfg, job, candidates, disc_info_by_title)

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

    suggested = _suggest_version(conn, cfg, versions, disc_info_by_title, job=job)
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


# A short film's title must be this close to TMDB's runtime, and every other
# title this much further from it, before runtime overrules longest-wins.
SHORT_FILM_TOLERANCE_MINUTES = 3.0
SHORT_FILM_MARGIN_MINUTES = 1.5


def _short_film_by_runtime(
    conn,
    cfg: AppConfig,
    job: dict[str, Any],
    candidates,
    disc_info_by_title: dict[int, dict[str, Any]],
) -> tuple[list[int], dict[int, list[int]]] | None:
    """
    The title to rip when the film is a short and a longer title sits beside it.

    Mickey's Christmas Carol runs 26 minutes; its Blu-ray also has a 29-minute
    title that plays four bonus cartoons back to back. Nothing on the disc is
    long enough to count as a cut of a feature, so nothing asked, and
    longest-wins ripped the cartoons under the film's name.

    This never pauses the job. Runtime decides only when TMDB's figure lands
    on one title and clearly misses the rest; otherwise None, and the longest
    title is ripped as before.
    """
    longest = max((c.duration_seconds for c in candidates), default=0.0)
    if longest <= 0 or longest >= MIN_FEATURE_VERSION_MINUTES * 60.0:
        return None
    versions = feature_versions(candidates, min_minutes=0.0)
    if len(versions) < 2:
        return None
    try:
        suggested = _suggest_version(
            conn, cfg, versions, disc_info_by_title, job=job, tolerance_minutes=SHORT_FILM_TOLERANCE_MINUTES
        )
    except Exception:  # noqa: BLE001 - a lookup must never fail the rip
        return None
    if not suggested:
        return None
    title_id, runtime = suggested
    picked = next(v for v in versions if v.title_id == title_id)
    if picked is versions[0]:
        return None
    miss = abs(picked.duration_minutes - runtime)
    if any(
        abs(v.duration_minutes - runtime) - miss < SHORT_FILM_MARGIN_MINUTES
        for v in versions
        if v is not picked
    ):
        return None

    twins = [
        c.title_id
        for c in sorted(candidates, key=lambda c: (c.is_full_screen, -c.size_bytes, c.title_id))
        if c.title_id != picked.title_id and abs(c.duration_seconds - picked.duration_seconds) <= 5
    ]
    append_job_log(
        conn=conn,
        job_id=str(job["id"]),
        level="INFO",
        message=(
            f"Title selection: title {picked.title_id} ({_format_length(picked.duration_seconds)}) matches "
            f"TMDB's {runtime:.0f}-minute runtime for the film; ripping it instead of the longest title, "
            f"title {versions[0].title_id} ({_format_length(versions[0].duration_seconds)})."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()
    return [picked.title_id], ({picked.title_id: twins} if twins else {})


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


def _suggest_version(
    conn,
    cfg: AppConfig,
    versions,
    disc_info_by_title,
    *,
    job: dict[str, Any] | None = None,
    tolerance_minutes: float = SUGGESTION_TOLERANCE_MINUTES,
) -> tuple[int, float] | None:
    """
    The cut whose length matches TMDB's runtime for the film, if one does.

    The film the job is already identified as comes first. Failing that, the
    names on the disc are searched, then the disc label: the names often carry
    an edition ("Bambi Signature Collection") that TMDB has no film under.
    """
    runtime = job_movie_runtime_minutes(conn, cfg, str(job["id"])) if job and job.get("id") else None
    if not runtime:
        queries: list[str] = []
        for version in versions:
            name = str((disc_info_by_title.get(version.title_id, {}).get("fields") or {}).get("2") or "")
            if name and name not in queries:
                queries.append(name)
        label = str((job or {}).get("disc_label") or "")
        if label and label not in queries:
            queries.append(label)
        runtime = lookup_movie_runtime_minutes(conn, cfg, queries) if queries else None
    if not runtime:
        return None
    best = min(versions, key=lambda v: abs(v.duration_minutes - runtime))
    if abs(best.duration_minutes - runtime) > tolerance_minutes:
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
        "pending": bool(job.get("awaiting_review")) and str(job.get("status")) == "ripping" and chosen is None,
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
# With rescue imaging standing by, a second failed scan is reason enough to
# switch: each one can take minutes, and the image is the better bet.
DISC_OPEN_ATTEMPTS_BEFORE_RESCUE = 2
DISC_OPEN_RETRY_DELAY_SECONDS = 30.0


def _drive_dropped_out_during_scan(makemkv_output: str) -> bool:
    """
    Whether the drive lost the disc while MakeMKV was listing its titles.

    MakeMKV carries on and reports success with whatever it could still read,
    so the list is short and its numbering is not the disc's. A Newsies
    Blu-ray scanned as three bonus features, the film itself "skipped", and
    the longest of them -- 22 minutes -- was filed as the film. A Lion King
    1 1/2 DVD scanned as six titles of nine, and "title 5" was something else
    by the time it was ripped. "NOT READY" is the drive having no disc to
    read; a scratch is a MEDIUM ERROR and leaves the list whole.
    """
    return any(
        line.startswith("MSG:2003,") and "NOT READY" in line for line in (makemkv_output or "").splitlines()
    )


def _log_scan_dropout(conn, job_id: str, attempt: int, attempts: int) -> None:
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="WARNING",
        message=(
            f"The drive lost the disc while it was being scanned (attempt {attempt} of {attempts}), so the "
            f"list of titles cannot be trusted; waiting {DISC_OPEN_RETRY_DELAY_SECONDS:.0f}s, then scanning again."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()


SCAN_DROPPED_OUT = (
    "The drive lost the disc while MakeMKV was scanning it, so the list of titles cannot be trusted "
    "and nothing was ripped. Check the disc is seated and clean, then press Resume."
)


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


def _scan_attempts(cfg: AppConfig, source_spec: str) -> int:
    """How many times to try scanning before giving up on this source."""
    if cfg.rescue_mode == "auto" and not source_spec.lower().startswith("iso:"):
        return DISC_OPEN_ATTEMPTS_BEFORE_RESCUE
    return DISC_OPEN_ATTEMPTS


def _log_open_retry(conn, job_id: str, what: str, attempt: int, attempts: int) -> None:
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="WARNING",
        message=(
            f"MakeMKV could not open the disc for the {what} (attempt {attempt} of "
            f"{attempts}); waiting {DISC_OPEN_RETRY_DELAY_SECONDS:.0f}s for the "
            "drive to settle, then trying again."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()


def _log_scan_timeout(conn, job_id: str, attempt: int, attempts: int, limit: int, next_limit: int) -> None:
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="WARNING",
        message=(
            f"The disc scan was still running after {limit}s and was stopped (attempt {attempt} of "
            f"{attempts}). Some drives take several minutes to open a copy-protected disc; "
            f"trying again with {next_limit}s."
        ),
        from_status=None,
        to_status=None,
    )
    conn.commit()


# The first line of the text a timed-out scan returns, followed by its limit.
SCAN_TIMED_OUT_MARKER = "SCAN_TIMED_OUT_AFTER_SECONDS:"
# A scan that times out with a doubled limit too is not going to finish.
MAX_SCAN_TIMEOUTS = 2


def _scan_timed_out(text: str) -> bool:
    return text.startswith(SCAN_TIMED_OUT_MARKER)


def _scan_limit_seconds(text: str) -> int:
    first_line = text.split("\n", 1)[0]
    try:
        return int(first_line[len(SCAN_TIMED_OUT_MARKER):].strip())
    except ValueError:
        return 0


def _scan_disc_with_retries(
    conn, cfg: AppConfig, job_id: str, source_spec: str, optical_drive: str | None
) -> tuple[str, dict[int, dict[str, Any]]]:
    """
    The disc-info scan, retried while the drive fails to open the disc.

    A scan that failed returns no text; one that ran but could not open the
    disc returns MakeMKV's output with "Failed to open disc". Both are retried
    after a pause. A scan that timed out was still working, so it is retried
    with double the time, and given up on after a second timeout -- the text
    it returns starts with SCAN_TIMED_OUT_MARKER. A scan that opened the disc
    and found nothing is an answer, not a failure, and is returned at once.
    """
    attempts = _scan_attempts(cfg, source_spec)
    limit = _disc_scan_timeout_seconds(cfg, optical_drive)
    timeouts = 0
    for attempt in range(1, attempts + 1):
        text, by_title = _read_makemkv_disc_info(
            makemkv_path=cfg.makemkv_path,
            source_spec=source_spec,
            timeout_seconds=limit,
            min_title_seconds=cfg.rip_min_title_seconds,
        )
        if _scan_timed_out(text):
            timeouts += 1
            next_limit = int(min(limit * 2, cfg.rip_timeout_seconds))
            if timeouts >= MAX_SCAN_TIMEOUTS or attempt == attempts or next_limit <= limit:
                return text, {}
            _log_scan_timeout(conn, job_id, attempt, attempts, limit, next_limit)
            limit = next_limit
            _wait_for_drive(conn, job_id, DISC_OPEN_RETRY_DELAY_SECONDS)
            continue
        opened = bool(text) and not _could_not_open_disc(text)
        dropped = _drive_dropped_out_during_scan(text)
        if attempt == attempts or _needs_registration(text) or ((by_title or opened) and not dropped):
            return text, by_title
        if dropped:
            _log_scan_dropout(conn, job_id, attempt, attempts)
        else:
            _log_open_retry(conn, job_id, "disc scan", attempt, attempts)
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
    conn,
    job_id: str,
    optical_drive: str | None,
    disc: dict[str, Any] | None,
    delay_seconds: float,
    *,
    give_up_seconds: float | None = None,
    never_seen: bool = False,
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
    patience = DRIVE_WAIT_FOR_DISC_SECONDS if give_up_seconds is None else give_up_seconds
    give_up_at = retry_at + patience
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
            if never_seen:
                detail = f"{where} is not showing a disc; waiting a few minutes for it to appear"
            elif now < retry_at:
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
            if never_seen:
                raise RipError(
                    f"{where} is not showing a disc: MakeMKV could not open it and Windows reports the drive "
                    f"empty, {round(patience / 60)} minutes on. The disc has usually not seated or spun up. "
                    "Take it out, put it back in, and press Resume."
                )
            raise RipError(
                f"The drive lost the disc partway through the rip and {where} has not shown it again for "
                f"{round(patience / 60)} minutes. Check the drive's cable and power, "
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

    A retry redoes only the title that was interrupted. Titles that finished
    are on the ledger (`_finished_title_files`) and stay where they are.

    Not retried: a stalled rip (the same unreadable spot will stall it again),
    and failures no second attempt can fix, such as an expired key.
    """
    disc = _disc_identity(optical_drive)
    log_path = kwargs.get("log_path")
    log_dir = Path(log_path).parent if log_path else None
    drive_failures = 0
    other_failures = 0
    while True:
        log_text, exit_code = _run_makemkv_rip_streaming(
            conn=conn, job_id=job_id, output_dir=output_dir, **kwargs
        )
        if exit_code == 0:
            return log_text, exit_code

        finished = _finished_file_names(log_dir, output_dir)
        could_not_open = (
            _could_not_open_disc(log_text)
            and not _needs_registration(log_text)
            and not any(path.name not in finished for path in output_dir.glob("*.mkv"))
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
                    "Titles that finished are kept and the interrupted one starts over; "
                    "the job waits as long as the same disc is in the drive."
                ),
                from_status=None,
                to_status=None,
            )
            conn.commit()
            _clear_stale_rip_output(output_dir, keep=finished)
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
        _clear_stale_rip_output(output_dir, keep=finished)
        _wait_for_drive(conn, job_id, DISC_OPEN_RETRY_DELAY_SECONDS)


# ---- the disc scan: skipped when it buys nothing, reused when still valid

DISC_SCAN_RECORD = "disc_scan.json"


def _disc_info_for_rip(
    conn,
    cfg: AppConfig,
    job_id: str,
    source_spec: str,
    optical_drive: str | None,
    log_dir: Path,
    *,
    from_image: bool = False,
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
    if from_image:
        # Title numbers must come from the image being ripped, not from what
        # a struggling drive managed to report earlier.
        _forget_disc_scan(log_dir)
        return _scan_rescue_image(conn, cfg, job_id, source_spec, log_dir)
    if _separate_scan_is_wasted(job, optical_drive):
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
    if disc_info_text and not _scan_timed_out(disc_info_text):
        disc_info_log = log_dir / "makemkv_disc_info.log"
        disc_info_log.write_text(disc_info_text, encoding="utf-8")
        if _could_not_open_disc(disc_info_text):
            # Ripping "all" next would fail the same way, after another
            # few minutes of the drive grinding.
            raise RipError(_describe_makemkv_failure(disc_info_text, disc_info_log))
        if _drive_dropped_out_during_scan(disc_info_text):
            # Ripping from this list files the wrong title, or a bonus
            # feature as the film.
            _forget_disc_scan(log_dir)
            raise RipError(f"{SCAN_DROPPED_OUT} See log: {disc_info_log}")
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
    elif _scan_timed_out(disc_info_text):
        _forget_disc_scan(log_dir)
        (log_dir / "makemkv_disc_info.log").write_text(disc_info_text, encoding="utf-8")
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message=(
                f"The disc scan was still running after {_scan_limit_seconds(disc_info_text)}s and was "
                "stopped, so the titles could not be listed. If this drive is slow to open discs, "
                "raise disc_scan_timeout_seconds in the config."
            ),
            from_status=None,
            to_status=None,
        )
        conn.commit()
        return {}
    else:
        append_job_log(
            conn=conn,
            job_id=job_id,
            level="WARNING",
            message=(
                "Disc-info scan unavailable."
                if cfg.rescue_mode == "auto"
                else "Disc-info scan unavailable; continuing with rip."
            ),
            from_status=None,
            to_status=None,
        )
    conn.commit()
    return disc_info_by_title


def _scan_rescue_image(
    conn, cfg: AppConfig, job_id: str, source_spec: str, log_dir: Path
) -> dict[int, dict[str, Any]]:
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message="Starting MakeMKV disc-info scan of the disc image.",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    _write_rescue_progress(conn, job_id, {"phase": "MakeMKV is scanning the image"})
    text, by_title = _read_makemkv_disc_info(
        makemkv_path=cfg.makemkv_path,
        source_spec=source_spec,
        timeout_seconds=_disc_scan_timeout_seconds(cfg, None),
        min_title_seconds=cfg.rip_min_title_seconds,
    )
    disc_info_log = log_dir / "makemkv_disc_info.log"
    if text:
        disc_info_log.write_text(text, encoding="utf-8")
    if not text or _could_not_open_disc(text) or not by_title:
        raise RipError(
            "MakeMKV could not read the disc image. Sectors it needs to find the titles were probably "
            "among those the drive could not read. Press Resume to try those sectors again; the same "
            f"disc in a different drive continues the same image. See log: {disc_info_log}"
        )
    append_job_log(
        conn=conn,
        job_id=job_id,
        level="INFO",
        message="Disc-info scan completed.",
        from_status=None,
        to_status=None,
    )
    conn.commit()
    return by_title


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

    A Blu-ray scan routinely takes one to three minutes because MakeMKV has to
    walk the playlist structure -- the previous 45s cap meant Blu-ray scans
    timed out, which silently discarded all title metadata and forced a
    rip-everything fallback on exactly the discs where ripping everything is
    most expensive. Copy-protected DVDs can be slower still: a slim laptop
    drive reading at 1x took about five minutes to open an Arrested
    Development DVD, so a 300s limit cut off every scan just short.
    """
    return int(min(cfg.rip_timeout_seconds, cfg.disc_scan_timeout_seconds))


# ---- titles that finished: kept across retries, never ripped twice

FINISHED_TITLES_RECORD = "finished_titles.json"


def _read_finished_record(log_dir: Path | None) -> dict[str, Any]:
    if log_dir is None:
        return {}
    try:
        record = json.loads((log_dir / FINISHED_TITLES_RECORD).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(record, dict) or not isinstance(record.get("titles"), dict):
        return {}
    return record


def _write_finished_record(log_dir: Path, record: dict[str, Any]) -> None:
    try:
        (log_dir / FINISHED_TITLES_RECORD).write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        # Without the ledger a retry rips everything again, as it always did.
        log.warning("could not write the finished-titles record", extra={"path": str(log_dir)})


def _finished_title_files(log_dir: Path | None, output_dir: Path) -> dict[str, list[str]]:
    """
    Titles an earlier attempt ripped completely, as selector -> file names.

    MakeMKV cannot resume a title, but a multi-title rip is one MakeMKV run per
    title, and a run that ended cleanly left a whole file. Every retry used to
    delete those too: a double feature on a drive that kept dropping out had to
    get both films through in one unbroken 40 GB pass, and five attempts that
    each read gigabytes cleanly produced nothing.

    A title counts only while every file it produced is still there at the
    size it had when MakeMKV finished it.
    """
    finished: dict[str, list[str]] = {}
    for selector, files in _read_finished_record(log_dir).get("titles", {}).items():
        if not isinstance(files, list) or not files:
            continue
        names: list[str] = []
        for entry in files:
            try:
                path = output_dir / str(entry["name"])
                if path.stat().st_size != int(entry["size"]):
                    break
            except (OSError, KeyError, TypeError, ValueError):
                break
            names.append(path.name)
        else:
            finished[str(selector)] = names
    return finished


def _finished_file_names(log_dir: Path | None, output_dir: Path) -> set[str]:
    return {name for names in _finished_title_files(log_dir, output_dir).values() for name in names}


def _begin_finished_titles(
    log_dir: Path, output_dir: Path, disc: dict[str, Any] | None, min_title_seconds: int
) -> set[str]:
    """
    Open the ledger for this run; return the file names worth keeping.

    Finished titles carry over from an earlier run only when it is provably the
    same disc (volume serial and label) under the same --minlength, since title
    numbers mean nothing otherwise. Anything less starts the ledger empty.
    """
    header = {"disc": disc, "min_title_seconds": int(min_title_seconds)}
    record = _read_finished_record(log_dir)
    same_disc = bool(disc) and all(record.get(key) == value for key, value in header.items())
    titles = (
        {selector: record["titles"][selector] for selector in _finished_title_files(log_dir, output_dir)}
        if same_disc
        else {}
    )
    _write_finished_record(log_dir, dict(header, titles=titles))
    return {str(entry["name"]) for files in titles.values() for entry in files}


def _record_finished_title(log_dir: Path, output_dir: Path, selector: str, names: set[str]) -> None:
    record = _read_finished_record(log_dir) or {"disc": None, "min_title_seconds": None, "titles": {}}
    files = []
    for name in sorted(names):
        try:
            files.append({"name": name, "size": (output_dir / name).stat().st_size})
        except OSError:
            return
    record["titles"][selector] = files
    _write_finished_record(log_dir, record)


def _forget_unwanted_finished_titles(log_dir: Path, output_dir: Path, selectors: list[str]) -> None:
    """Drop finished titles this run did not select, files and all."""
    record = _read_finished_record(log_dir)
    unwanted = [selector for selector in record.get("titles", {}) if selector not in selectors]
    if not unwanted:
        return
    for selector in unwanted:
        for entry in record["titles"].pop(selector) or []:
            try:
                (output_dir / str(entry["name"])).unlink(missing_ok=True)
            except (OSError, KeyError, TypeError):
                pass
    _write_finished_record(log_dir, record)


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

    # The whole-disc pass has no per-title runs to keep.
    log_dir = log_path.parent
    if title_ids:
        _forget_unwanted_finished_titles(log_dir, output_dir, selectors)
        finished = _finished_title_files(log_dir, output_dir)
    else:
        finished = {}

    _archive_attempt_log(log_path)
    with open(log_path, "w", encoding="utf-8") as lf:
        for index, selector in enumerate(selectors, start=1):
            _ensure_job_still_ripping(conn, job_id)
            if selector in finished:
                lf.write(
                    f"NOTE: title {selector} was ripped by an earlier attempt "
                    f"({', '.join(finished[selector])}); kept, not ripped again.\n\n"
                )
                lf.flush()
                append_job_log(
                    conn=conn,
                    job_id=job_id,
                    level="INFO",
                    message=(
                        f"Title {selector} ({index} of {len(selectors)}) finished ripping on an earlier "
                        "attempt; keeping it."
                    ),
                    from_status=None,
                    to_status=None,
                )
                conn.commit()
                continue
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
            lf.flush()
            run_starts_at = lf.tell()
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

            # ...and exits 0 when it saved some titles and failed the rest.
            # Brother Bear, ripped whole because the scan could not open the
            # disc: three ten-minute extras saved, then the drive dropped out
            # in the film. "3 titles saved, 6 failed", exit code 0, and the
            # job went on to identify a film it did not have.
            if exit_code == 0 and _new_outputs(output_dir, before):
                lost = _failed_titles_that_matter(_read_log_from(log_path, run_starts_at))
                if lost:
                    lf.write(f"\n{PARTIAL_SAVE_NOTE} {lost}; treating as a failure.\n")
                    lf.flush()
                    exit_code = MAKEMKV_SAVED_SOME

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
            if title_ids:
                _record_finished_title(log_dir, output_dir, selector, _new_outputs(output_dir, before))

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
# ...nor for "I saved some titles and failed others that may be the content".
MAKEMKV_SAVED_SOME = -4
# Written to the MakeMKV log when a partly saved rip is refused. The failure
# message and rip recovery both recognise it.
PARTIAL_SAVE_NOTE = "NOTE: exited 0 but failed to save"
# A failed title shorter than this share of the longest saved one is an extra,
# and losing it does not fail the rip. Episodes and features are not that
# much shorter than each other.
FAILED_EXTRA_SHARE = 0.5


def _read_log_from(log_path: Path, offset: int) -> str:
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(offset)
            return handle.read()
    except (OSError, ValueError):
        return ""


def _failed_titles_that_matter(run_text: str) -> str | None:
    """
    What one MakeMKV run failed to save, when that could be the content.

    None when every title was saved, or when all the failures are clearly
    extras: each under half the length of the longest title that did save. A
    scratched trailer should not cost a disc whose film ripped.

    Lengths come from MakeMKV's "Title #N was added" lines, which it writes
    in the order it numbers the output files. If a failed title's length
    cannot be found that way, it is assumed to matter.
    """
    summary = re.findall(r'^MSG:5004,\d+,\d+,"(\d+) titles saved, (\d+) failed"', run_text, flags=re.MULTILINE)
    if not summary or int(summary[-1][1]) == 0:
        return None
    saved_count, failed_count = int(summary[-1][0]), int(summary[-1][1])

    lengths: list[float] = []
    seen: set[str] = set()
    for label, hours, minutes, seconds in re.findall(
        r'^MSG:3028,\d+,\d+,"Title #(\S+) was added \(\d+ cell\(s\), (\d+):(\d\d):(\d\d)\)',
        run_text,
        flags=re.MULTILINE,
    ):
        if label not in seen:
            seen.add(label)
            lengths.append(int(hours) * 3600 + int(minutes) * 60 + int(seconds))
    failed = sorted(
        {int(n) for n in re.findall(r'^MSG:5003,\d+,\d+,"Failed to save title (\d+) to file', run_text, flags=re.MULTILINE)}
    )
    plainly = f"{failed_count} of {saved_count + failed_count} title(s)"
    if not failed or not lengths or max(failed) >= len(lengths):
        return plainly

    failed_set = set(failed)
    longest_saved = max((length for i, length in enumerate(lengths) if i not in failed_set), default=0.0)
    longest_failed_index = max(failed, key=lambda i: lengths[i])
    longest_failed = lengths[longest_failed_index]
    if longest_saved > 0 and longest_failed < longest_saved * FAILED_EXTRA_SHARE:
        return None
    return f"{plainly}, among them title {longest_failed_index} ({_format_length(longest_failed)})"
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

    partial = re.search(re.escape(PARTIAL_SAVE_NOTE.lower()) + r" ([^;\n]+);", lowered)
    if partial:
        return (
            f"MakeMKV saved only part of the disc: it failed to save {partial.group(1)}. "
            "The titles it did save are not the whole content, so the rip was not accepted. "
            f"Clean the disc and retry; if it keeps failing, try another drive. See log: {log_path}"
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
    except subprocess.TimeoutExpired as exc:
        # Not a failure to open: the scan was still working when stopped. The
        # caller needs to tell the two apart -- retrying a timeout with the
        # same limit just repeats it, and blaming the disc sends people off
        # cleaning one that reads fine.
        partial = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        return (
            f"{SCAN_TIMED_OUT_MARKER} {timeout_seconds}\n"
            f"COMMAND: {' '.join(cmd)}\n\nSTDOUT (until stopped):\n{partial}\n"
        ), {}
    except OSError:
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


def _ensure_drive_available(
    conn, job_id: str, optical_drive: str | None, *, need_media: bool = True
) -> None:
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
    if not need_media:
        return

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


def _clear_stale_rip_output(rip_output_dir: Path, keep: set[str] | frozenset[str] = frozenset()) -> int:
    """Remove what a failed attempt left, except the files named in `keep`."""
    removed = 0
    if not rip_output_dir.exists():
        return removed
    for path in rip_output_dir.iterdir():
        if not path.is_file() or path.name in keep:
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
