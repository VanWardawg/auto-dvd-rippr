"""
Re-encode finalized outputs before they are copied to the NAS.

A DVD rip from MakeMKV is MPEG-2 at 4-8 GB an hour. Re-encoding it to HEVC
or H.264 cuts that by a factor of three to five with no visible loss at
sensible quality settings, and doing it here -- between renaming and the
copy -- means only the small file ever crosses the network and the NAS never
holds a file that is about to be replaced.

The stage works on the files in staging_root/jobs/<id>/finalized/, which
naming.py builds as copies of the rips, so the original rip is untouched and
a failed encode never costs a re-rip.

It is safe to run again at any point:
- every encode goes to a temporary file that is only moved into place once
  ffmpeg exits cleanly, so a crash leaves the previous file intact;
- a file whose video is already in the target codec is skipped, so a resumed
  job does not encode the same file twice (and lose quality doing it).
"""

from __future__ import annotations

import queue
import shlex
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AppConfig
from .logger import get_logger
from .progress import upsert_progress
from .state import append_job_log, get_job

log = get_logger("transcode")

TEMP_MARKER = ".transcoding"

# ffprobe codec_name for each family of ffmpeg encoder. Used to tell whether
# a file has already been through this stage.
_CODEC_FAMILIES = {
    "hevc": ("libx265", "hevc_"),
    "h264": ("libx264", "h264_"),
    "av1": ("libsvtav1", "libaom-av1", "librav1e", "av1_"),
}


class TranscodeError(RuntimeError):
    pass


def target_codec_name(encoder: str) -> str | None:
    """The codec_name ffprobe reports for files made by this encoder."""
    enc = encoder.strip().lower()
    for codec, prefixes in _CODEC_FAMILIES.items():
        if any(enc == p or (p.endswith("_") and enc.startswith(p)) for p in prefixes):
            return codec
    return None


def quality_args(encoder: str, quality: int) -> list[str]:
    """
    The constant-quality flag for this encoder.

    Each hardware encoder spells "constant quality" differently; software
    x264/x265/SVT-AV1 all take -crf.
    """
    enc = encoder.lower()
    q = str(quality)
    if "nvenc" in enc:
        return ["-rc", "vbr", "-cq", q, "-b:v", "0"]
    if "qsv" in enc:
        return ["-global_quality", q]
    if "amf" in enc:
        return ["-rc", "cqp", "-qp_i", q, "-qp_p", q, "-qp_b", q]
    if "videotoolbox" in enc:
        return ["-q:v", q]
    return ["-crf", q]


def _ten_bit_pix_fmt(encoder: str) -> str | None:
    """
    10-bit output for HEVC and AV1: it avoids banding in dark gradients and
    costs nothing in size. H.264 stays 8-bit, since 10-bit H.264 plays almost
    nowhere.
    """
    enc = encoder.lower()
    if target_codec_name(enc) not in ("hevc", "av1"):
        return None
    if enc.startswith("lib"):
        return "yuv420p10le"
    return "p010le"  # hardware encoders take 10-bit input as P010


# Containers written with ffmpeg's mp4 muxer: .m4v is MP4 under another name.
MP4_CONTAINERS = {"mp4", "m4v"}


def build_ffmpeg_command(cfg: AppConfig, source: Path, temp_target: Path) -> list[str]:
    container = cfg.transcode_container
    cmd = [
        cfg.ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-i",
        str(source),
    ]
    if container == "mkv":
        # Keep every audio track and every subtitle track. DVD subtitles are
        # bitmaps (dvd_subtitle), which MKV carries as-is.
        cmd += ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-c", "copy"]
    else:
        # MP4 cannot hold bitmap subtitles, so they are left out rather than
        # failing the encode. The log says so.
        cmd += ["-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart"]
    cmd += ["-map_chapters", "0", "-c:v", cfg.transcode_video_codec]
    cmd += quality_args(cfg.transcode_video_codec, cfg.transcode_quality)
    if cfg.transcode_preset:
        cmd += ["-preset", cfg.transcode_preset]
    if cfg.transcode_deinterlace:
        # deint=interlaced only touches frames flagged as interlaced, so
        # progressive and soft-telecined film content passes through.
        cmd += ["-vf", "bwdif=mode=send_frame:deint=interlaced"]
    pix_fmt = _ten_bit_pix_fmt(cfg.transcode_video_codec)
    if pix_fmt:
        cmd += ["-pix_fmt", pix_fmt]
    if container in MP4_CONTAINERS and target_codec_name(cfg.transcode_video_codec) == "hevc":
        # Apple players and several Plex clients refuse HEVC tagged hev1.
        cmd += ["-tag:v", "hvc1"]
    if cfg.transcode_extra_args:
        cmd += shlex.split(cfg.transcode_extra_args, posix=True)
    cmd += [
        # Sparse subtitle streams otherwise overflow the muxing queue.
        "-max_muxing_queue_size", "4096",
        "-progress", "pipe:1",
        "-nostats",
        "-f", "matroska" if container == "mkv" else "mp4",
        str(temp_target),
    ]
    return cmd


def _probe(cfg: AppConfig, path: Path) -> tuple[str | None, float | None]:
    """Return (first video codec_name, duration in seconds) for a file."""
    cmd = [
        cfg.ffprobe_path,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name:format=duration",
        "-of", "default=noprint_wrappers=1",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise TranscodeError(f"ffprobe failed on {path.name}: {exc}") from exc
    if proc.returncode != 0:
        raise TranscodeError(f"ffprobe could not read {path.name}: {proc.stderr.strip()[:300]}")
    codec: str | None = None
    duration: float | None = None
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "codec_name" and codec is None:
            codec = value.strip() or None
        elif key == "duration":
            try:
                duration = float(value)
            except ValueError:
                pass
    return codec, duration


def _job_still_transcoding(conn, job_id: str) -> bool:
    try:
        job = get_job(conn, job_id)
    except sqlite3.Error:
        # A busy database is not a reason to abandon an hour of encoding.
        return True
    return bool(job) and str(job.get("status") or "") == "transcoding"


def _run_ffmpeg(
    conn,
    cfg: AppConfig,
    job_id: str,
    cmd: list[str],
    *,
    duration: float | None,
    index: int,
    count: int,
    name: str,
    log_file,
) -> None:
    log.info("running ffmpeg transcode", extra={"command": " ".join(cmd)})
    log_file.write(f"COMMAND: {' '.join(cmd)}\n\n")
    log_file.flush()
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise TranscodeError(f"Failed to execute ffmpeg: {exc}") from exc

    assert proc.stdout is not None and proc.stderr is not None
    lines: queue.Queue[str | None] = queue.Queue()

    def pump_stdout() -> None:
        try:
            for raw in proc.stdout:
                lines.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    stderr_tail: list[str] = []

    def pump_stderr() -> None:
        # ffmpeg writes its diagnostics here. Drain it so the pipe never
        # fills and blocks the encode; keep the tail for the error message.
        try:
            for raw in proc.stderr:
                log_file.write(raw)
                stderr_tail.append(raw.rstrip())
                del stderr_tail[:-20]
        except (OSError, ValueError):
            pass

    threading.Thread(target=pump_stdout, daemon=True).start()
    err_thread = threading.Thread(target=pump_stderr, daemon=True)
    err_thread.start()

    started = time.monotonic()
    last_advance_at = started
    last_beat = 0.0
    out_seconds = 0.0
    speed: float | None = None
    stall_timeout = cfg.transcode_stall_timeout_seconds
    stalled = cancelled = False
    stdout_open = True

    while True:
        try:
            raw = lines.get(timeout=1.0) if stdout_open else None
        except queue.Empty:
            raw = ""
        if raw is None:
            stdout_open = False
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        elif raw:
            key, _, value = raw.strip().partition("=")
            if key in ("out_time_us", "out_time_ms"):
                # Both are microseconds; out_time_ms is a historical misnomer.
                try:
                    seconds = int(value) / 1_000_000
                except ValueError:
                    seconds = out_seconds
                if seconds > out_seconds:
                    out_seconds = seconds
                    last_advance_at = time.monotonic()
            elif key == "speed":
                try:
                    speed = float(value.rstrip("x"))
                except ValueError:
                    pass

        now = time.monotonic()
        if stall_timeout > 0 and now - last_advance_at > stall_timeout:
            log_file.write(f"\nNOTE: no progress for {int(now - last_advance_at)}s; ffmpeg was stopped.\n")
            proc.kill()
            stalled = True
            break

        if now - last_beat >= 1.0:
            last_beat = now
            if not _job_still_transcoding(conn, job_id):
                proc.kill()
                cancelled = True
                break
            fraction = min(out_seconds / duration, 1.0) if duration else 0.0
            eta = (duration - out_seconds) / speed if duration and speed else None
            try:
                upsert_progress(
                    conn,
                    job_id,
                    stage="transcoding",
                    kind="transcoding",
                    current_units=round(fraction * 100, 2),
                    total_units=100.0,
                    unit="percent",
                    rate_per_second=speed,
                    eta_seconds=eta,
                    detail=f"Encoding {name}" + (f" at {speed:.1f}x" if speed else ""),
                    title_index=index,
                    title_count=count,
                )
                conn.execute(
                    "UPDATE jobs SET updated_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), job_id),
                )
                conn.commit()
            except sqlite3.Error as exc:
                log.warning(
                    "could not record transcode progress; continuing",
                    extra={"job_id": job_id, "error": str(exc)},
                )
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass

    code = proc.wait()
    err_thread.join(timeout=5)
    log_file.flush()
    if cancelled:
        raise TranscodeError("Transcode stopped: the job left the transcoding stage.")
    if stalled:
        raise TranscodeError(
            f"ffmpeg made no progress on {name} for {stall_timeout}s and was stopped."
        )
    if code != 0:
        tail = " | ".join(line for line in stderr_tail[-3:] if line)
        raise TranscodeError(f"ffmpeg exited with code {code} on {name}: {tail[:400]}")


def _clear_stale_temps(finalize_root: Path) -> None:
    """Remove half-written encodes left by a run that crashed or was killed."""
    if not finalize_root.exists():
        return
    for path in finalize_root.rglob(f"*{TEMP_MARKER}.*"):
        try:
            path.unlink()
        except OSError:
            log.warning("could not remove stale transcode temp", extra={"path": str(path)})


def transcode_job_outputs(conn, cfg: AppConfig, job_id: str) -> dict[str, Any]:
    """
    Encode every finalized output of a job in place.

    Returns {"encoded": [...], "skipped": [...]} and raises TranscodeError on
    the first failure, leaving the job to be resumed from this stage.
    """
    result: dict[str, Any] = {"job_id": job_id, "encoded": [], "skipped": []}
    if not cfg.transcode_enabled:
        return result

    target_codec = target_codec_name(cfg.transcode_video_codec)
    finalize_root = Path(cfg.staging_root) / "jobs" / job_id / "finalized"
    _clear_stale_temps(finalize_root)

    rows = conn.execute(
        """
        SELECT id, local_path, transfer_status
        FROM outputs
        WHERE job_id = ?
        ORDER BY id ASC
        """,
        (job_id,),
    ).fetchall()
    # Only files still waiting for the copy. Outputs naming could not place
    # (collision skips) are transfer's to report, and a file already on the
    # NAS must not change underneath its recorded checksum.
    todo = [row for row in rows if str(row["transfer_status"]) == "pending"]

    log_path = Path(cfg.staging_root) / "jobs" / job_id / "transcode.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with open(log_path, "a", encoding="utf-8") as log_file:
        for index, row in enumerate(todo, start=1):
            source = Path(str(row["local_path"]))
            if not source.exists():
                raise TranscodeError(f"Finalized file is missing: {source}")

            codec, duration = _probe(cfg, source)
            final_path = source.with_suffix(f".{cfg.transcode_container}")
            if target_codec and codec == target_codec and source == final_path:
                result["skipped"].append({"output_id": int(row["id"]), "path": str(source), "reason": "already_encoded"})
                continue

            temp_path = final_path.with_name(f"{final_path.stem}{TEMP_MARKER}{final_path.suffix}")
            before_bytes = source.stat().st_size
            append_job_log(
                conn, job_id, "INFO",
                f"Transcoding {source.name} ({index}/{len(todo)}) with {cfg.transcode_video_codec}.",
                None, None,
            )
            conn.commit()

            cmd = build_ffmpeg_command(cfg, source, temp_path)
            try:
                _run_ffmpeg(
                    conn, cfg, job_id, cmd,
                    duration=duration, index=index, count=len(todo),
                    name=source.name, log_file=log_file,
                )
            except TranscodeError:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                raise

            if not temp_path.exists() or temp_path.stat().st_size == 0:
                raise TranscodeError(f"ffmpeg produced no output for {source.name}.")

            # The encode is complete; only now touch the finalized file.
            temp_path.replace(final_path)
            after_bytes = final_path.stat().st_size
            if final_path != source:
                conn.execute(
                    "UPDATE outputs SET local_path = ? WHERE id = ?",
                    (str(final_path), int(row["id"])),
                )
                conn.commit()
                try:
                    source.unlink()
                except OSError:
                    log.warning("could not remove pre-transcode file", extra={"path": str(source)})

            note = " Subtitles were dropped: MP4 cannot carry DVD subtitles." if cfg.transcode_container in MP4_CONTAINERS else ""
            append_job_log(
                conn, job_id, "INFO",
                f"Transcoded {final_path.name}: {before_bytes / 1024**3:.2f} GB -> "
                f"{after_bytes / 1024**3:.2f} GB.{note}",
                None, None,
            )
            conn.commit()
            result["encoded"].append({
                "output_id": int(row["id"]),
                "path": str(final_path),
                "bytes_before": before_bytes,
                "bytes_after": after_bytes,
            })

    return result
