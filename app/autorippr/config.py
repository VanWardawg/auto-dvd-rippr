import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


REQUIRED_KEYS = (
    "tmdb_api_key",
    "makemkv_path",
    "ffmpeg_path",
    "ffprobe_path",
    "staging_root",
    "nas_root",
)

ENV_OVERRIDES = {
    "tmdb_api_key": "TMDB_API_KEY",
    "makemkv_path": "MAKEMKV_PATH",
    "ffmpeg_path": "FFMPEG_PATH",
    "ffprobe_path": "FFPROBE_PATH",
    "staging_root": "STAGING_ROOT",
    "nas_root": "NAS_ROOT",
    "db_path": "DB_PATH",
    "log_path": "LOG_PATH",
}

VALID_LIBRARY_TYPES = {"tv", "movies", "both"}
VALID_ORDER_MODES = {"aired", "dvd", "absolute"}
VALID_COLLISION_POLICIES = {"skip", "overwrite"}
VALID_TITLE_SELECTION_MODES = {"auto", "all"}
VALID_TRANSCODE_CONTAINERS = {"mkv", "mp4", "m4v"}


class ConfigError(ValueError):
    pass


def _is_blank_or_placeholder(value: Any) -> bool:
    if not isinstance(value, str):
        return True
    normalized = value.strip()
    if not normalized:
        return True
    upper = normalized.upper()
    return upper.startswith("REPLACE_WITH_") or upper.startswith("YOUR_")


def _as_int(value: Any, default: int, minimum: int = 0) -> int:
    """
    Coerce a config value to a whole number, tolerating strings.

    The settings form saves every field as text, and a person can leave one
    blank or type "2.5". Neither should stop the app from starting.
    """
    try:
        return max(minimum, int(float(str(value).strip())))
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    """
    Coerce a config value to bool, tolerating strings.

    The settings UI round-trips every field as text, so a checkbox can arrive
    as the string "false" -- which is truthy in Python. Parse it properly
    rather than trusting bool().
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off", ""):
            return False
    return default


@dataclass(frozen=True)
class AppConfig:
    tmdb_api_key: str
    makemkv_path: str
    ffmpeg_path: str
    ffprobe_path: str
    staging_root: str
    nas_root: str
    db_path: str
    log_path: str
    plex_library_type: str = "both"
    default_order_mode: str = "aired"
    min_episode_minutes: float = 10.0
    max_episode_minutes: float = 90.0
    show_overrides: dict[str, Any] = field(default_factory=dict)
    rip_timeout_seconds: int = 7200
    tmdb_confidence_threshold: float = 0.75
    transfer_retry_count: int = 3
    transfer_backoff_seconds: int = 3
    collision_policy: str = "skip"
    # "auto" picks the titles worth ripping from the disc scan; "all" restores
    # the previous behaviour of ripping every title MakeMKV reports.
    rip_title_selection: str = "auto"
    # Titles shorter than this are ignored entirely. Must be used identically
    # for the disc scan and the rip -- MakeMKV renumbers titles after
    # filtering, so a mismatch would shift the selected title IDs.
    rip_min_title_seconds: int = 120
    # Blu-ray playlist scans routinely take 1-3 minutes; the old hard-coded
    # 45s cap timed them out and discarded the title metadata.
    disc_scan_timeout_seconds: int = 300
    # Eject as soon as nothing needs the disc any more -- after identification,
    # including when the job pauses for review. Ripping alone is not enough:
    # DVD menu analysis reads VIDEO_TS straight off the drive. The name is kept
    # for config compatibility. With continuous mode this turns a session into
    # "drop the next disc in the open tray" with no UI interaction at all.
    eject_after_rip: bool = False
    # Read each transferred file back off the NAS and compare it to the hash
    # computed while copying. This is genuine end-to-end verification, but it
    # doubles transfer time, so it is opt-in. The stored checksum is correct
    # either way -- it is now taken from the source stream during the copy.
    verify_transfers: bool = False
    # Delete the staged rip once its output is confirmed on the NAS. A rip is
    # several gigabytes and is reproducible from the disc, so on a machine with
    # limited staging space this is the difference between working through a
    # collection and stopping every few discs to clear room by hand. Database
    # records are kept, so the NAS path and checksum survive the files.
    clear_local_after_transfer: bool = False
    # Kill a rip that has neither advanced nor written anything for this long.
    # A disc with an unreadable spot leaves MakeMKV re-reading the same sector
    # indefinitely -- one rip sat at 49% for a day -- and nothing in the app
    # said so. 0 turns the check off.
    rip_stall_timeout_seconds: int = 900
    # How many times to run a rip again, unasked, after it fails partway. Every
    # one of the first 25 recorded rip failures was cured by pressing Resume;
    # the cost was the 26 hours the jobs spent waiting for someone to press it.
    rip_auto_retries: int = 1
    # A drive that stops seeing the disc -- "MEDIUM NOT PRESENT - TRAY OPEN"
    # partway through a read -- is a different failure from a bad disc: nothing
    # is wrong with the media, and the same rip usually works once the drive
    # settles. These get their own, larger budget, spaced out: the first retry
    # waits rip_drive_retry_minutes, and each one after waits twice as long,
    # up to half an hour. 0 retries turns it off.
    rip_drive_retries: int = 8
    rip_drive_retry_minutes: int = 2
    # POST a small JSON document here when a job needs a person, fails, or
    # finishes. Empty means no notifications. The URL is a secret: see
    # notify.py.
    notify_webhook_url: str = ""
    # Re-encode finalized files before the NAS copy. Off by default: an encode
    # takes far longer than the rip, and the right settings depend on the
    # machine (a GPU encoder is ten times faster than libx265).
    transcode_enabled: bool = False
    # Any ffmpeg video encoder: libx265, libx264, libsvtav1, hevc_nvenc,
    # hevc_qsv, hevc_amf, ...
    transcode_video_codec: str = "libx265"
    # CRF for software encoders, CQ / global_quality for hardware. Lower is
    # better and bigger. 18-22 is visually lossless for DVD sources with x265.
    transcode_quality: int = 20
    # Encoder speed preset. Empty leaves it to the encoder's default.
    transcode_preset: str = "medium"
    # mkv keeps every audio and subtitle track. mp4 drops DVD subtitles,
    # because MP4 cannot carry bitmap subtitles. m4v is the same MP4 file
    # under the extension Apple's apps expect.
    transcode_container: str = "mkv"
    # Deinterlace frames flagged as interlaced (bwdif). Leave off for film
    # content; turn on for interlaced TV discs.
    transcode_deinterlace: bool = False
    # Extra ffmpeg output arguments, appended as-is, e.g. "-x265-params pools=4".
    transcode_extra_args: str = ""
    # Stop an encode that has not advanced for this long. 0 turns it off.
    transcode_stall_timeout_seconds: int = 600


def load_config(config_path: str) -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        raise ConfigError(
            f"Config file not found: {config_path}. "
            "Create one from app\\config.example.json."
        )

    try:
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {config_path}: {exc}") from exc

    merged = dict(raw)
    for key, env_name in ENV_OVERRIDES.items():
        env_value = os.getenv(env_name)
        if env_value is not None and env_value != "":
            merged[key] = env_value

    missing: list[str] = []
    for key in REQUIRED_KEYS:
        val = merged.get(key)
        if _is_blank_or_placeholder(val):
            missing.append(key)

    if missing:
        detail = ", ".join(missing)
        raise ConfigError(
            f"Missing required config key(s): {detail}. "
            "Set them in config.json or matching environment variables."
        )

    library_type = str(merged.get("plex_library_type", "both")).strip().lower()
    if library_type not in VALID_LIBRARY_TYPES:
        raise ConfigError(
            "Invalid plex_library_type. Expected one of: tv, movies, both."
        )

    order_mode = str(merged.get("default_order_mode", "aired")).strip().lower()
    if order_mode not in VALID_ORDER_MODES:
        raise ConfigError(
            "Invalid default_order_mode. Expected one of: aired, dvd, absolute."
        )

    collision_policy = str(merged.get("collision_policy", "skip")).strip().lower()
    if collision_policy not in VALID_COLLISION_POLICIES:
        raise ConfigError(
            "Invalid collision_policy. Expected one of: skip, overwrite."
        )

    title_selection = str(merged.get("rip_title_selection", "auto")).strip().lower()
    if title_selection not in VALID_TITLE_SELECTION_MODES:
        raise ConfigError(
            "Invalid rip_title_selection. Expected one of: auto, all."
        )

    transcode_container = str(merged.get("transcode_container", "mkv")).strip().lower()
    if transcode_container not in VALID_TRANSCODE_CONTAINERS:
        raise ConfigError(
            "Invalid transcode_container. Expected one of: mkv, mp4, m4v."
        )

    staging_root = str(merged["staging_root"]).strip()
    db_path = str(merged.get("db_path") or Path(staging_root) / "autorippr.db")
    log_path = str(merged.get("log_path") or Path(staging_root) / "autorippr.log")

    return AppConfig(
        tmdb_api_key=str(merged["tmdb_api_key"]).strip(),
        makemkv_path=str(merged["makemkv_path"]).strip(),
        ffmpeg_path=str(merged["ffmpeg_path"]).strip(),
        ffprobe_path=str(merged["ffprobe_path"]).strip(),
        staging_root=staging_root,
        nas_root=str(merged["nas_root"]).strip(),
        db_path=db_path,
        log_path=log_path,
        plex_library_type=library_type,
        default_order_mode=order_mode,
        min_episode_minutes=float(merged.get("min_episode_minutes", 10.0)),
        max_episode_minutes=float(merged.get("max_episode_minutes", 90.0)),
        show_overrides=dict(merged.get("show_overrides", {})),
        rip_timeout_seconds=int(merged.get("rip_timeout_seconds", 7200)),
        tmdb_confidence_threshold=float(merged.get("tmdb_confidence_threshold", 0.75)),
        transfer_retry_count=int(merged.get("transfer_retry_count", 3)),
        transfer_backoff_seconds=int(merged.get("transfer_backoff_seconds", 3)),
        collision_policy=collision_policy,
        rip_title_selection=title_selection,
        rip_min_title_seconds=int(merged.get("rip_min_title_seconds", 120)),
        disc_scan_timeout_seconds=int(merged.get("disc_scan_timeout_seconds", 300)),
        eject_after_rip=_as_bool(merged.get("eject_after_rip"), False),
        verify_transfers=_as_bool(merged.get("verify_transfers"), False),
        clear_local_after_transfer=_as_bool(merged.get("clear_local_after_transfer"), False),
        rip_stall_timeout_seconds=_as_int(merged.get("rip_stall_timeout_seconds", 900), 900),
        rip_auto_retries=_as_int(merged.get("rip_auto_retries", 1), 1),
        rip_drive_retries=_as_int(merged.get("rip_drive_retries", 8), 8),
        rip_drive_retry_minutes=_as_int(merged.get("rip_drive_retry_minutes", 2), 2, minimum=1),
        notify_webhook_url=str(merged.get("notify_webhook_url") or "").strip(),
        transcode_enabled=_as_bool(merged.get("transcode_enabled"), False),
        transcode_video_codec=str(merged.get("transcode_video_codec") or "libx265").strip(),
        transcode_quality=_as_int(merged.get("transcode_quality", 20), 20),
        transcode_preset=str(merged.get("transcode_preset", "medium") or "").strip(),
        transcode_container=transcode_container,
        transcode_deinterlace=_as_bool(merged.get("transcode_deinterlace"), False),
        transcode_extra_args=str(merged.get("transcode_extra_args") or "").strip(),
        transcode_stall_timeout_seconds=_as_int(merged.get("transcode_stall_timeout_seconds", 600), 600),
    )

