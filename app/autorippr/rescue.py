"""
Rescue imaging: copy a disc to a file sector by sector, resumably.

MakeMKV reads a title front to back and gives up when the drive does. A drive
that drops the disc 300 MB into a film leaves nothing to show for the attempt,
and the next attempt starts from zero and dies somewhere else.

This reads the disc itself instead, into an image file, and keeps a map of
which sectors have been read. An error costs the sector it happened on and
nothing more: the copy moves on, comes back to the gaps later from the other
direction, and a second run -- after a dropout, a reboot, or with the disc in
a different drive -- picks up from the map without re-reading anything it
already has. MakeMKV then opens the image as it would the disc, so decryption
and title selection stay where they were.

Sectors that never read are left as zeros in the image. In a film that is a
glitch of a frame or two; without this it is no film.

The approach is GNU ddrescue's. Nothing here knows about video: the module
copies sectors and can be tested against a fake device.
"""

from __future__ import annotations

import json
import mmap
import os
import platform
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

SECTOR_BYTES = 2048

UNTRIED = "?"
GOOD = "+"
# A block read failed; which of its sectors are actually bad is not yet known.
SUSPECT = "*"
BAD = "-"
STATUSES = (UNTRIED, GOOD, SUSPECT, BAD)

MAP_VERSION = 1


class ReadError(Exception):
    """The drive could not return these sectors; the disc is still there."""


class DeviceGone(Exception):
    """The drive stopped showing the disc at all. Nothing is known about the sectors."""


class SectorLocked(Exception):
    """
    The drive refused the read because the sector is copy protected and nothing
    has authenticated with the drive since the disc went in. The sector is not
    bad; it will read once the drive is unlocked.
    """


class RescueLocked(Exception):
    """The disc is copy protected and the drive could not be unlocked. Everything is saved."""


class RescueCancelled(Exception):
    """The caller asked the copy to stop. The map and image are saved first."""


class Device(Protocol):
    def total_sectors(self) -> int: ...

    def read(self, sector: int, count: int) -> bytes: ...

    def reopen(self) -> None: ...

    def close(self) -> None: ...


# ---------------------------------------------------------------- the map


class RescueMap:
    """
    Which sectors of the disc are in the image.

    Kept as sorted, non-overlapping, merged ranges covering the whole disc, so
    it stays a handful of entries however large the disc is.
    """

    def __init__(self, total_sectors: int, ranges: list[tuple[int, int, str]] | None = None) -> None:
        self.total_sectors = int(total_sectors)
        if ranges is None:
            ranges = [(0, self.total_sectors, UNTRIED)] if self.total_sectors > 0 else []
        self._ranges: list[list[Any]] = [[int(s), int(n), str(st)] for s, n, st in ranges]
        self._validate()

    def _validate(self) -> None:
        position = 0
        for start, length, status in self._ranges:
            if start != position or length <= 0 or status not in STATUSES:
                raise ValueError("rescue map ranges do not cover the disc in order")
            position = start + length
        if position != self.total_sectors:
            raise ValueError("rescue map does not cover the whole disc")

    def mark(self, start: int, length: int, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        start = max(0, int(start))
        end = min(self.total_sectors, start + int(length))
        if end <= start:
            return
        rebuilt: list[list[Any]] = []
        placed = False
        for r_start, r_length, r_status in self._ranges:
            r_end = r_start + r_length
            if r_end <= start or r_start >= end:
                rebuilt.append([r_start, r_length, r_status])
                continue
            if r_start < start:
                rebuilt.append([r_start, start - r_start, r_status])
            if not placed:
                rebuilt.append([start, end - start, status])
                placed = True
            if r_end > end:
                rebuilt.append([end, r_end - end, r_status])
        merged: list[list[Any]] = []
        for item in rebuilt:
            if merged and merged[-1][2] == item[2]:
                merged[-1][1] += item[1]
            else:
                merged.append(item)
        self._ranges = merged

    def ranges(self, status: str | None = None) -> list[tuple[int, int, str]]:
        return [(s, n, st) for s, n, st in self._ranges if status is None or st == status]

    def count(self, status: str) -> int:
        return sum(n for _, n, st in self._ranges if st == status)

    def status_at(self, sector: int) -> str:
        for start, length, status in self._ranges:
            if start <= sector < start + length:
                return status
        raise IndexError(sector)

    @property
    def complete(self) -> bool:
        """Every sector has been settled one way or the other."""
        return self.count(UNTRIED) == 0 and self.count(SUSPECT) == 0

    def to_dict(self) -> dict[str, Any]:
        return {"total_sectors": self.total_sectors, "ranges": [list(r) for r in self._ranges]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RescueMap":
        return cls(int(data["total_sectors"]), [tuple(r) for r in data["ranges"]])


# ---------------------------------------------------------- map on disk


def load_state(map_path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(map_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != MAP_VERSION:
        return None
    try:
        data["map"] = RescueMap.from_dict(data["map"])
    except (KeyError, TypeError, ValueError):
        return None
    return data


def save_state(map_path: Path, rescue_map: RescueMap, disc: dict[str, Any] | None, stats: dict[str, Any]) -> None:
    """Written to a temporary file and renamed, so a crash cannot leave half a map."""
    payload = {
        "version": MAP_VERSION,
        "disc": disc or {},
        "map": rescue_map.to_dict(),
        "stats": stats,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    map_path = Path(map_path)
    tmp = map_path.with_suffix(map_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, map_path)


def same_disc(saved: dict[str, Any] | None, disc: dict[str, Any] | None) -> bool:
    """
    Whether a saved map belongs to the disc now being read.

    Size must match. Serial and label are compared when both sides have them:
    a drive too far gone to mount the disc cannot report either, and the map
    must still be usable from it.
    """
    if not saved or not disc:
        return False
    if int(saved.get("total_sectors") or 0) != int(disc.get("total_sectors") or 0):
        return False
    for key in ("volume_serial", "volume_label"):
        if saved.get(key) and disc.get(key) and saved.get(key) != disc.get(key):
            return False
    # A copy made file by file (FileLayout) is only good for a disc holding
    # the same files at the same sizes.
    if saved.get("files") and disc.get("files"):
        if [list(item) for item in saved["files"]] != [list(item) for item in disc["files"]]:
            return False
    return True


# ------------------------------------------------------------- the copy


@dataclass
class RescueOptions:
    # Sectors per read while things are going well. 64 is 128 KiB.
    block_sectors: int = 64
    # After a failed block, how far to jump ahead; doubles with each failure
    # in a row, up to the maximum, so a damaged band is crossed in a few reads
    # rather than ground through.
    skip_sectors: int = 256
    max_skip_sectors: int = 32768
    # Further passes over sectors that failed on their own.
    retry_passes: int = 2
    # A read that takes the drive down this many times is treated as a failed
    # read and stepped over. One is enough: nothing is written off by it, the
    # spot is come back to in the later passes, and on the disc this was
    # written for every read in a 6 MB band cost a dropout and half a minute.
    dropouts_per_spot: int = 1
    save_every_seconds: float = 20.0
    progress_every_seconds: float = 2.0
    # How long to spend on the hard parts -- everything after the first pass:
    # going back over what was jumped, isolating bad sectors, retrying them.
    # A spot that drops the drive costs half a minute a sector, so without a
    # limit a few megabytes of damage is days. What is left when the time runs
    # out stays in the map as unread and the next run takes it up again.
    # 0 means no limit.
    settle_budget_seconds: float = 0.0


@dataclass
class RescueResult:
    total_sectors: int
    good_sectors: int
    bad_sectors: int
    unsettled_sectors: int
    dropouts: int
    seconds: float
    complete: bool
    bad_ranges: list[tuple[int, int]] = field(default_factory=list)

    @property
    def good_fraction(self) -> float:
        return self.good_sectors / self.total_sectors if self.total_sectors else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_sectors": self.total_sectors,
            "good_sectors": self.good_sectors,
            "bad_sectors": self.bad_sectors,
            "unsettled_sectors": self.unsettled_sectors,
            "dropouts": self.dropouts,
            "seconds": round(self.seconds, 1),
            "complete": self.complete,
            "good_percent": round(self.good_fraction * 100.0, 4),
            "bad_mb": round(self.bad_sectors * SECTOR_BYTES / 1048576.0, 3),
            "bad_ranges": [list(r) for r in self.bad_ranges[:200]],
        }


class _Run:
    """One invocation of the copy. Holds what the phases share."""

    def __init__(
        self,
        device: Device,
        image,
        map_path: Path,
        rescue_map: RescueMap,
        disc: dict[str, Any] | None,
        options: RescueOptions,
        should_continue: Callable[[], bool] | None,
        on_progress: Callable[[dict[str, Any]], None] | None,
        wait_for_disc: Callable[[], None] | None,
        stats: dict[str, Any],
        unlock: Callable[[Callable[[], bool]], None] | None = None,
    ) -> None:
        self.device = device
        self.image = image
        self.map_path = map_path
        self.map = rescue_map
        self.disc = disc
        self.options = options
        self.should_continue = should_continue
        self.on_progress = on_progress
        self.wait_for_disc = wait_for_disc
        self.unlock = unlock
        self.stats = stats
        self.started = time.monotonic()
        self.last_save = self.started
        self.last_progress = 0.0
        self.good_at_start = rescue_map.count(GOOD)
        self.phase = "copying"
        self.position = 0
        self.dropouts_here: dict[int, int] = {}
        self.settling_since: float | None = None

    # -- bookkeeping

    def save(self) -> None:
        self.image.flush()
        try:
            os.fsync(self.image.fileno())
        except (OSError, AttributeError):
            pass
        self.stats["seconds"] = round(float(self.stats.get("seconds_before", 0.0)) + time.monotonic() - self.started, 1)
        save_state(self.map_path, self.map, self.disc, self.stats)
        self.last_save = time.monotonic()

    def tick(self, force: bool = False) -> None:
        now = time.monotonic()
        if self.should_continue is not None and not self.should_continue():
            self.save()
            raise RescueCancelled()
        if now - self.last_save >= self.options.save_every_seconds:
            self.save()
        if self.on_progress is not None and (force or now - self.last_progress >= self.options.progress_every_seconds):
            self.last_progress = now
            good = self.map.count(GOOD)
            elapsed = max(now - self.started, 0.001)
            rate = (good - self.good_at_start) * SECTOR_BYTES / elapsed
            left = self.map.count(UNTRIED)
            # An average over the easy part says nothing about the hard part:
            # 2 MB/s for the whole disc, then minutes per block on the damage.
            # Past the first pass there is a time limit instead of an estimate.
            first_pass = self.phase == "copying"
            budget = self.options.settle_budget_seconds
            self.on_progress(
                {
                    "phase": self.phase,
                    "position_sector": self.position,
                    "total_sectors": self.map.total_sectors,
                    "good_sectors": good,
                    "bad_sectors": self.map.count(BAD),
                    "suspect_sectors": self.map.count(SUSPECT),
                    "untried_sectors": left,
                    "dropouts": int(self.stats.get("dropouts", 0)),
                    "bytes_per_second": rate if first_pass else None,
                    "eta_seconds": (left * SECTOR_BYTES / rate) if first_pass and rate > 0 and left else None,
                    # time.monotonic() at which the hard parts are given up on.
                    "settle_deadline": (
                        self.settling_since + budget if budget and self.settling_since is not None else None
                    ),
                }
            )

    def out_of_time(self) -> bool:
        budget = self.options.settle_budget_seconds
        if not budget or self.settling_since is None:
            return False
        return time.monotonic() - self.settling_since > budget

    # -- reading

    def read(self, sector: int, count: int) -> bytes | None:
        """
        The sectors, or None if the drive could not read them.

        A dropout is waited out and the read tried again; a spot that keeps
        taking the drive down is reported as unreadable so the copy can move
        past it.
        """
        self.position = sector
        unlocked_here = False
        while True:
            try:
                data = self.device.read(sector, count)
            except ReadError:
                return None
            except SectorLocked as exc:
                # Not a bad sector, and not to be recorded as one. A drive
                # forgets it was unlocked whenever it drops the disc, so this
                # can come up again in the middle of a copy.
                self.save()
                if self.unlock is None or unlocked_here:
                    raise RescueLocked(str(exc)) from exc
                self.stats["unlocks"] = int(self.stats.get("unlocks", 0)) + 1
                self.unlock(lambda: self._released(sector, count))
                unlocked_here = True
                continue
            except DeviceGone:
                self.stats["dropouts"] = int(self.stats.get("dropouts", 0)) + 1
                seen = self.dropouts_here.get(sector, 0) + 1
                self.dropouts_here[sector] = seen
                self.save()
                self.recover()
                if seen >= self.options.dropouts_per_spot:
                    return None
                # The drive that comes back is a locked one.
                unlocked_here = False
                continue
            if len(data) != count * SECTOR_BYTES:
                return None
            return data

    def _released(self, sector: int, count: int) -> bool:
        """
        Whether the drive now hands the sectors over. Asked while unlocking.

        The whole block that was refused is asked for again: protection is per
        sector, and the first sector of a refused block is often not one of
        the protected ones.
        """
        try:
            self.device.read(sector, count)
        except SectorLocked:
            return False
        except (ReadError, DeviceGone):
            # No longer refused for being protected; the copy will find out
            # what is wrong with it in the ordinary way.
            return True
        return True

    def recover(self) -> None:
        """Wait for the disc to come back and reopen the device."""
        while True:
            if self.should_continue is not None and not self.should_continue():
                raise RescueCancelled()
            if self.wait_for_disc is not None:
                self.wait_for_disc()
            try:
                self.device.reopen()
                return
            except DeviceGone:
                if self.wait_for_disc is None:
                    raise
                continue

    def store(self, sector: int, data: bytes) -> None:
        self.image.seek(sector * SECTOR_BYTES)
        self.image.write(data)
        self.map.mark(sector, len(data) // SECTOR_BYTES, GOOD)

    # -- phases

    def copy_forward(self) -> None:
        """Front to back, jumping ahead over trouble and leaving it for later."""
        self.phase = "copying"
        block = self.options.block_sectors
        skip = 0
        cursor = 0
        while True:
            target = next(((s, n) for s, n, _ in self.map.ranges(UNTRIED) if s + n > cursor), None)
            if target is None:
                return
            start = max(target[0], cursor)
            count = min(block, target[0] + target[1] - start)
            data = self.read(start, count)
            if data is not None:
                self.store(start, data)
                cursor = start + count
                # Eased off rather than dropped: damage comes in bands with
                # readable patches in them, and one good block is not the
                # far side.
                skip = skip // 2 if skip // 2 >= self.options.skip_sectors else 0
            else:
                self.map.mark(start, count, SUSPECT)
                skip = min(max(skip * 2, self.options.skip_sectors), self.options.max_skip_sectors)
                cursor = start + count + skip
            self.tick()

    def copy_backward(self) -> None:
        """What the forward pass jumped over, approached from the far side."""
        self.phase = "copying (reverse)"
        self.settling_since = time.monotonic()
        block = self.options.block_sectors
        while True:
            untried = self.map.ranges(UNTRIED)
            if not untried:
                return
            for start, length, _ in reversed(untried):
                end = start + length
                while end > start:
                    if self.out_of_time():
                        return
                    count = min(block, end - start)
                    first = end - count
                    data = self.read(first, count)
                    if data is not None:
                        self.store(first, data)
                    else:
                        self.map.mark(first, count, SUSPECT)
                    end = first
                    self.tick()

    def scrape(self) -> None:
        """Failed blocks, one sector at a time, to find which sectors are really bad."""
        self.phase = "isolating bad sectors"
        for start, length, _ in self.map.ranges(SUSPECT):
            for sector in range(start, start + length):
                if self.out_of_time():
                    return
                data = self.read(sector, 1)
                if data is not None:
                    self.store(sector, data)
                else:
                    self.map.mark(sector, 1, BAD)
                self.tick()

    def retry(self, pass_number: int) -> None:
        self.phase = f"retrying bad sectors (pass {pass_number})"
        ranges = self.map.ranges(BAD)
        if pass_number % 2 == 0:
            ranges = list(reversed(ranges))
        for start, length, _ in ranges:
            sectors = range(start, start + length)
            for sector in sectors if pass_number % 2 else reversed(sectors):
                if self.out_of_time():
                    return
                data = self.read(sector, 1)
                if data is not None:
                    self.store(sector, data)
                self.tick()


def rescue_disc(
    device: Device,
    image_path: Path,
    map_path: Path,
    *,
    disc: dict[str, Any] | None = None,
    options: RescueOptions | None = None,
    should_continue: Callable[[], bool] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    wait_for_disc: Callable[[], None] | None = None,
    unlock: Callable[[Callable[[], bool]], None] | None = None,
    layout: "FileLayout | None" = None,
) -> RescueResult:
    """
    Copy the disc into image_path, resuming from map_path if it describes the
    same disc. Returns what was and was not read. Raises RescueCancelled, with
    everything saved, if should_continue() turns false.

    With a layout, image_path is a folder and the copy is the disc's files
    under it instead of one image: the device's sectors are those files laid
    end to end (see FileLayout).

    unlock is called when the drive refuses a copy-protected sector. It is
    given a function that says whether the drive has released the sector yet,
    so it can stop as soon as that is true.
    """
    options = options or RescueOptions()
    image_path, map_path = Path(image_path), Path(map_path)
    total = int(device.total_sectors())
    if total <= 0:
        raise DeviceGone("the drive reports an empty disc")
    disc = dict(disc or {}, total_sectors=total)
    if layout is not None:
        if layout.total_sectors != total:
            raise ValueError("the layout and the device disagree about the size of the disc")
        disc["files"] = layout.to_list()

    saved = load_state(map_path)
    stats: dict[str, Any] = {"dropouts": 0, "runs": 0, "seconds_before": 0.0}
    if saved and bool(saved.get("disc", {}).get("files")) != (layout is not None):
        saved = None
    if saved and image_path.exists() and same_disc(saved.get("disc"), disc):
        rescue_map: RescueMap = saved["map"]
        stats.update(saved.get("stats") or {})
        stats["seconds_before"] = float(stats.get("seconds", 0.0))
        # A map from a drive that could not mount the disc has no serial;
        # keep whichever side knows more.
        disc = {**(saved.get("disc") or {}), **{k: v for k, v in disc.items() if v}}
    else:
        rescue_map = RescueMap(total)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        if layout is not None:
            # Another disc's files must not be left among this one's.
            if image_path.is_dir():
                shutil.rmtree(image_path)
            image_path.mkdir()
        else:
            with open(image_path, "wb"):
                pass
    stats["runs"] = int(stats.get("runs", 0)) + 1

    if layout is not None:
        image = FolderImage(image_path, layout)
    else:
        image = open(image_path, "r+b")
    with image:
        # Full size from the start: MakeMKV must find the filesystem's last
        # sectors where it expects them even if they were never read.
        image.truncate(total * SECTOR_BYTES)
        run = _Run(
            device, image, map_path, rescue_map, disc, options, should_continue, on_progress, wait_for_disc, stats, unlock
        )
        try:
            run.copy_forward()
            run.copy_backward()
            run.scrape()
            for number in range(1, options.retry_passes + 1):
                if rescue_map.count(BAD) == 0:
                    break
                run.retry(number)
        finally:
            run.save()
        run.phase = "done"
        run.tick(force=True)

    return RescueResult(
        total_sectors=total,
        good_sectors=rescue_map.count(GOOD),
        bad_sectors=rescue_map.count(BAD),
        unsettled_sectors=rescue_map.count(UNTRIED) + rescue_map.count(SUSPECT),
        dropouts=int(stats.get("dropouts", 0)),
        seconds=float(stats.get("seconds", 0.0)),
        complete=rescue_map.complete,
        bad_ranges=[(s, n) for s, n, _ in rescue_map.ranges(BAD)],
    )


# ------------------------------------------------------ the real drive

# Windows error codes that mean "the disc is not there" rather than "this
# sector will not read".
_GONE_WINERRORS = {
    2,  # ERROR_FILE_NOT_FOUND: the drive letter has gone
    3,  # ERROR_PATH_NOT_FOUND
    15,  # ERROR_INVALID_DRIVE
    21,  # ERROR_NOT_READY: no disc, tray open, still spinning up
    55,  # ERROR_DEV_NOT_EXIST
    433,  # ERROR_NO_SUCH_DEVICE
    1006,  # ERROR_FILE_INVALID: the volume was changed under an open handle
    1110,  # ERROR_MEDIA_CHANGED
    1112,  # ERROR_NO_MEDIA_IN_DRIVE
    1167,  # ERROR_DEVICE_NOT_CONNECTED
    1617,  # ERROR_DEVICE_REMOVED
}

# STG_E_CSS_*: the drive will not hand over a scrambled sector until a player
# has authenticated with it. Seen on a real disc as 0x80030309, "the read
# failed because the sector is encrypted".
_LOCKED_WINERRORS = {0x80030305, 0x80030306, 0x80030307, 0x80030308, 0x80030309, 0x8003030A}

_FSCTL_ALLOW_EXTENDED_DASD_IO = 0x00090083
_IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
_IOCTL_CDROM_GET_DRIVE_GEOMETRY_EX = 0x00024050
_IOCTL_STORAGE_CHECK_VERIFY = 0x002D4800


class WindowsDiscDevice:
    """
    The raw volume behind a drive letter, e.g. "D:".

    Goes to the Win32 calls directly rather than through open(): the C runtime
    folds every failure into an errno, and telling "this sector is bad" from
    "the disc has gone" needs the real error code.
    """

    def __init__(self, drive: str) -> None:
        if platform.system().lower() != "windows":
            raise OSError("raw disc access is implemented for Windows only")
        self.drive = drive.strip().rstrip("\\/").upper()
        if len(self.drive) != 2 or self.drive[1] != ":":
            raise ValueError(f"not a drive letter: {drive!r}")
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        ]
        k32.SetFilePointerEx.restype = wintypes.BOOL
        k32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        self._k32 = k32
        self._handle = None
        self._total: int | None = None
        self.last_error = 0
        self._open()

    def _fail(self, what: str) -> Exception:
        code = self._ctypes.get_last_error()
        self.last_error = code
        text = self._ctypes.FormatError(code).strip()
        if code & 0xFFFFFFFF in _LOCKED_WINERRORS:
            return SectorLocked(f"{what}: {text}")
        if code in _GONE_WINERRORS:
            return DeviceGone(f"{what}: {text} (Windows error {code})")
        return ReadError(f"{what}: {text} (Windows error {code})")

    def _open(self) -> None:
        self.close()
        generic_read, share_read_write, open_existing = 0x80000000, 0x00000003, 3
        handle = self._k32.CreateFileW(
            "\\\\.\\" + self.drive, generic_read, share_read_write, None, open_existing, 0, None
        )
        if handle is None or handle == self._wintypes.HANDLE(-1).value:
            raise self._fail(f"opening {self.drive}")
        self._handle = handle
        self._ioctl(_FSCTL_ALLOW_EXTENDED_DASD_IO, 0)

    def _ioctl(self, code: int, out_size: int) -> bytes | None:
        if self._handle is None:
            return None
        buffer = self._ctypes.create_string_buffer(out_size) if out_size else None
        returned = self._wintypes.DWORD(0)
        ok = self._k32.DeviceIoControl(
            self._handle, code, None, 0, buffer, out_size, self._ctypes.byref(returned), None
        )
        if not ok:
            self.last_error = self._ctypes.get_last_error()
            return None
        return buffer.raw[: returned.value] if buffer is not None else b""

    def total_sectors(self) -> int:
        if self._total is None:
            raw = self._ioctl(_IOCTL_DISK_GET_LENGTH_INFO, 8)
            length = int.from_bytes(raw, "little") if raw and len(raw) >= 8 else 0
            if length <= 0:
                # DISK_GEOMETRY_EX: 24 bytes of geometry, then the size.
                raw = self._ioctl(_IOCTL_CDROM_GET_DRIVE_GEOMETRY_EX, 40)
                length = int.from_bytes(raw[24:32], "little") if raw and len(raw) >= 32 else 0
            if length <= 0:
                raise DeviceGone(f"{self.drive} does not report a disc size")
            self._total = length // SECTOR_BYTES
        return self._total

    def read(self, sector: int, count: int) -> bytes:
        if self._handle is None:
            raise DeviceGone(f"{self.drive} is not open")
        size = count * SECTOR_BYTES
        failure: Exception | None = None
        if not self._k32.SetFilePointerEx(self._handle, sector * SECTOR_BYTES, None, 0):
            failure = self._fail(f"seeking to sector {sector}")
        else:
            buffer = self._ctypes.create_string_buffer(size)
            got = self._wintypes.DWORD(0)
            if not self._k32.ReadFile(self._handle, buffer, size, self._ctypes.byref(got), None):
                failure = self._fail(f"reading sector {sector}")
            elif got.value != size:
                failure = ReadError(f"short read at sector {sector}")
        if failure is None:
            return buffer.raw
        if isinstance(failure, ReadError) and not isinstance(failure, SectorLocked) and not self._media_ready():
            # A drive that has dropped the disc can answer a read with a plain
            # I/O error. Taken at its word, every sector asked for until the
            # disc came back would be written off as bad.
            failure = DeviceGone(f"{failure}; the drive no longer reports a disc")
        raise failure

    def _media_ready(self) -> bool:
        """Whether the drive says a disc is loaded and readable right now."""
        return self._ioctl(_IOCTL_STORAGE_CHECK_VERIFY, 0) is not None

    def reopen(self) -> None:
        self._open()
        if self._total is not None:
            previous, self._total = self._total, None
            if self.total_sectors() != previous:
                raise ReadError("a disc of a different size is now in the drive")

    def close(self) -> None:
        if getattr(self, "_handle", None) is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None


# ------------------------------------------- a disc copied as its files
#
# A sector image of a Blu-ray is no use: MakeMKV will not open one (Dumbo,
# 2026-12-06). It does open a folder of the disc's files, still encrypted, with
# the discatt.dat its own backup writes beside them. So a Blu-ray is copied
# file by file -- by the same engine, with the same map: the files are laid end
# to end as one run of sectors, each taking whole sectors, and "sector N" means
# a place in one of them.
#
# The files are read through the filesystem, which also means no raw access to
# the drive and so no administrator rights.

# The film is in the streams; everything else is small and MakeMKV cannot open
# the copy without it. So everything else is read first.
_STREAM_SUFFIXES = (".m2ts", ".ssif")


class FileLayout:
    """The files of a disc, in copy order, as (path with forward slashes, bytes)."""

    def __init__(self, files: list[tuple[str, int]] | list[list[Any]]) -> None:
        self.files: list[tuple[str, int]] = [(str(path), int(size)) for path, size in files]
        self._first: list[int] = []
        position = 0
        for _, size in self.files:
            self._first.append(position)
            position += (size + SECTOR_BYTES - 1) // SECTOR_BYTES
        self.total_sectors = position

    def to_list(self) -> list[list[Any]]:
        return [[path, size] for path, size in self.files]

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FileLayout) and self.files == other.files

    def spans(self) -> list[tuple[str, int, int]]:
        """(path, first sector, sector count) for every file with anything in it."""
        return [
            (path, first, (size + SECTOR_BYTES - 1) // SECTOR_BYTES)
            for (path, size), first in zip(self.files, self._first)
            if size > 0
        ]

    def pieces(self, sector: int, count: int) -> list[tuple[int, int, int]]:
        """
        The run of sectors as (file number, first sector within it, sector
        count) pieces: a run can cross from one file into the next.
        """
        if sector < 0 or count <= 0 or sector + count > self.total_sectors:
            raise ValueError(f"sectors {sector}+{count} are outside the disc")
        found: list[tuple[int, int, int]] = []
        end = sector + count
        for index, (first, (_, size)) in enumerate(zip(self._first, self.files)):
            length = (size + SECTOR_BYTES - 1) // SECTOR_BYTES
            start = max(sector, first)
            stop = min(end, first + length)
            if stop > start:
                found.append((index, start - first, stop - start))
            if first >= end:
                break
        return found


def disc_file_layout(root: Path | str) -> FileLayout:
    """
    The layout of the files under root (a disc's drive, e.g. "D:\\").

    Raises DeviceGone if the disc is not there to be listed, ReadError if it is
    there and its directories will not read.
    """
    root = Path(root)
    found: list[tuple[str, int]] = []

    def failed(error: OSError) -> None:
        raise error

    try:
        if not root.is_dir():
            raise DeviceGone(f"{root} is not showing a disc")
        for folder, _, names in os.walk(root, onerror=failed):
            for name in names:
                path = Path(folder) / name
                found.append((path.relative_to(root).as_posix(), path.stat().st_size))
    except OSError as exc:
        if getattr(exc, "winerror", None) in _GONE_WINERRORS or not root.is_dir():
            raise DeviceGone(f"listing {root}: {exc}") from exc
        raise ReadError(f"listing {root}: {exc}") from exc
    found.sort(key=lambda item: (item[0].lower().endswith(_STREAM_SUFFIXES), item[0].lower()))
    return FileLayout(found)


class FolderImage:
    """
    Where a copy made to a FileLayout is written: the files themselves, under
    a folder. Takes the place of the single image file, so it is sought and
    written by position in the run of sectors.
    """

    _OPEN_AT_ONCE = 4

    def __init__(self, root: Path, layout: FileLayout) -> None:
        self.root = Path(root)
        self.layout = layout
        self._position = 0
        self._open: dict[int, Any] = {}

    def __enter__(self) -> "FolderImage":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _path(self, index: int) -> Path:
        return self.root.joinpath(*self.layout.files[index][0].split("/"))

    def truncate(self, _size: int | None = None) -> None:
        """Every file at its full size, read or not, as MakeMKV expects to find it."""
        for index, (_, size) in enumerate(self.layout.files):
            path = self._path(index)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file():
                with open(path, "wb"):
                    pass
            if path.stat().st_size != size:
                with open(path, "r+b") as handle:
                    handle.truncate(size)

    def _handle(self, index: int):
        handle = self._open.get(index)
        if handle is None:
            while len(self._open) >= self._OPEN_AT_ONCE:
                oldest = next(iter(self._open))
                self._open.pop(oldest).close()
            handle = open(self._path(index), "r+b")
            self._open[index] = handle
        return handle

    def seek(self, position: int) -> None:
        self._position = int(position)

    def write(self, data: bytes) -> None:
        sector, offset = divmod(self._position, SECTOR_BYTES)
        if offset or len(data) % SECTOR_BYTES:
            raise ValueError("a folder image is written in whole sectors")
        taken = 0
        for index, first, count in self.layout.pieces(sector, len(data) // SECTOR_BYTES):
            size = self.layout.files[index][1]
            start = first * SECTOR_BYTES
            # The last sector of a file is padding past the file's end.
            keep = min(count * SECTOR_BYTES, size - start)
            handle = self._handle(index)
            handle.seek(start)
            handle.write(data[taken : taken + keep])
            taken += count * SECTOR_BYTES
        self._position += len(data)

    def flush(self) -> None:
        for handle in self._open.values():
            try:
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                pass

    def close(self) -> None:
        for handle in self._open.values():
            try:
                handle.close()
            except OSError:
                pass
        self._open = {}


# Read without the system cache from this size up, so that a failed read is
# the sectors asked for and not the cache's read-ahead around them. Smaller
# files go through the cache: some are stored inside their own directory entry,
# where uncached reads are not always allowed.
_UNCACHED_FROM_BYTES = 1048576
_FILE_FLAG_NO_BUFFERING = 0x20000000
_FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
_ERROR_INVALID_PARAMETER = 87


class WindowsDiscFiles:
    """
    A disc's files, read through the filesystem and presented as one run of
    sectors in the order of a FileLayout. root is the drive, e.g. "D:\\".
    """

    def __init__(self, root: Path | str) -> None:
        if platform.system().lower() != "windows":
            raise OSError("reading a disc's files this way is implemented for Windows only")
        import ctypes
        from ctypes import wintypes

        self.root = Path(root)
        self._ctypes = ctypes
        self._wintypes = wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        ]
        k32.SetFilePointerEx.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        self._k32 = k32
        self._handle = None
        self._handle_index: int | None = None
        self._handle_cached = False
        # Files that turned out not to allow uncached reads.
        self._cached_only: set[int] = set()
        self._buffer_map: mmap.mmap | None = None
        self._buffer = None
        self.last_error = 0
        self.layout = disc_file_layout(self.root)
        if self.layout.total_sectors <= 0:
            raise DeviceGone(f"{self.root} is not showing any files")

    def total_sectors(self) -> int:
        return self.layout.total_sectors

    def _fail(self, what: str) -> Exception:
        code = self._ctypes.get_last_error()
        self.last_error = code
        text = self._ctypes.FormatError(code).strip()
        if code in _GONE_WINERRORS:
            return DeviceGone(f"{what}: {text} (Windows error {code})")
        return ReadError(f"{what}: {text} (Windows error {code})")

    def _close_handle(self) -> None:
        if self._handle is not None:
            self._k32.CloseHandle(self._handle)
        self._handle = None
        self._handle_index = None

    def _open_file(self, index: int) -> None:
        if self._handle is not None and self._handle_index == index:
            return
        self._close_handle()
        path, size = self.layout.files[index]
        full = str(self.root.joinpath(*path.split("/")))
        generic_read, share_read, open_existing = 0x80000000, 0x00000001, 3
        cached = size < _UNCACHED_FROM_BYTES or index in self._cached_only
        handle = None
        if not cached:
            flags = _FILE_FLAG_NO_BUFFERING | _FILE_FLAG_SEQUENTIAL_SCAN
            handle = self._k32.CreateFileW(full, generic_read, share_read, None, open_existing, flags, None)
            if handle is None or handle == self._wintypes.HANDLE(-1).value:
                if self._ctypes.get_last_error() != _ERROR_INVALID_PARAMETER:
                    raise self._fail(f"opening {path}")
                cached = True
        if cached:
            handle = self._k32.CreateFileW(
                full, generic_read, share_read, None, open_existing, _FILE_FLAG_SEQUENTIAL_SCAN, None
            )
            if handle is None or handle == self._wintypes.HANDLE(-1).value:
                raise self._fail(f"opening {path}")
        self._handle = handle
        self._handle_index = index
        self._handle_cached = cached

    def _aligned(self, size: int):
        """A buffer on a page boundary, which uncached reads insist on."""
        if self._buffer_map is None or len(self._buffer_map) < size:
            self._buffer = None
            if self._buffer_map is not None:
                self._buffer_map.close()
            self._buffer_map = mmap.mmap(-1, max(size, 64 * SECTOR_BYTES))
            self._buffer = (self._ctypes.c_char * len(self._buffer_map)).from_buffer(self._buffer_map)
        return self._buffer

    def _read_piece(self, index: int, first: int, count: int) -> bytes:
        path, size = self.layout.files[index]
        start = first * SECTOR_BYTES
        wanted = count * SECTOR_BYTES
        expected = min(wanted, size - start)
        for _ in range(2):
            self._open_file(index)
            buffer = self._aligned(wanted)
            got = self._wintypes.DWORD(0)
            if not self._k32.SetFilePointerEx(self._handle, start, None, 0):
                raise self._fail(f"seeking in {path}")
            if self._k32.ReadFile(self._handle, buffer, wanted, self._ctypes.byref(got), None):
                break
            code = self._ctypes.get_last_error()
            if code == _ERROR_INVALID_PARAMETER and not self._handle_cached:
                # This file, or this filesystem, will not be read uncached.
                self._cached_only.add(index)
                self._close_handle()
                continue
            raise self._fail(f"reading {path} at {start}")
        else:
            raise ReadError(f"reading {path} at {start}: not readable with or without the cache")
        if got.value != expected:
            raise ReadError(f"short read of {path} at {start}")
        return bytes(self._buffer_map[:expected]).ljust(wanted, bytes(1))

    def read(self, sector: int, count: int) -> bytes:
        try:
            return b"".join(
                self._read_piece(index, first, length) for index, first, length in self.layout.pieces(sector, count)
            )
        except ReadError as failure:
            if not self._media_ready():
                # As with the raw drive: a drive that has dropped the disc can
                # answer with a plain I/O error, and those sectors are not bad.
                self._close_handle()
                raise DeviceGone(f"{failure}; the drive no longer shows the disc") from failure
            raise
        except DeviceGone:
            self._close_handle()
            raise

    def _media_ready(self) -> bool:
        try:
            return self.root.is_dir()
        except OSError:
            return False

    def reopen(self) -> None:
        self._close_handle()
        if disc_file_layout(self.root) != self.layout:
            raise ReadError("a disc with different files is now in the drive")

    def close(self) -> None:
        self._close_handle()
        self._buffer = None
        if self._buffer_map is not None:
            try:
                self._buffer_map.close()
            except (BufferError, ValueError):
                pass
            self._buffer_map = None


# -------------------------------------------------- what kind of disc

def image_is_dvd_video(image_path: Path) -> bool | None:
    """
    Whether the image is a DVD-Video disc, from its ISO 9660 root directory.

    DVDs carry an ISO 9660 filesystem beside UDF, with VIDEO_TS at the root;
    Blu-rays are UDF only. None means the sectors needed were not readable.
    """
    try:
        with open(image_path, "rb") as image:
            image.seek(16 * SECTOR_BYTES)
            pvd = image.read(SECTOR_BYTES)
            if len(pvd) < SECTOR_BYTES or not any(pvd):
                return None
            if pvd[1:6] != b"CD001":
                return False
            root = pvd[156:190]
            extent = int.from_bytes(root[2:6], "little")
            size = min(int.from_bytes(root[10:14], "little"), 16 * SECTOR_BYTES)
            image.seek(extent * SECTOR_BYTES)
            directory = image.read(size)
    except OSError:
        return None
    if not any(directory):
        return None
    return b"VIDEO_TS" in directory


def image_files(image_path: Path, max_entries: int = 4000) -> list[tuple[str, int, int]]:
    """
    The files on a DVD image as (path, first sector, sector count), from its
    ISO 9660 directories. Empty when they cannot be read.

    Used to say what a run of unreadable sectors actually cost: the film, a
    menu, or the padding between them.
    """
    found: list[tuple[str, int, int]] = []
    try:
        with open(image_path, "rb") as image:
            image.seek(16 * SECTOR_BYTES)
            pvd = image.read(SECTOR_BYTES)
            if len(pvd) < SECTOR_BYTES or pvd[1:6] != b"CD001":
                return []
            pending = [("", int.from_bytes(pvd[158:162], "little"), int.from_bytes(pvd[166:170], "little"))]
            seen: set[int] = set()
            while pending and len(found) < max_entries:
                prefix, extent, size = pending.pop()
                if extent in seen or size <= 0 or size > 64 * SECTOR_BYTES:
                    continue
                seen.add(extent)
                image.seek(extent * SECTOR_BYTES)
                directory = image.read(size)
                offset = 0
                while offset < len(directory):
                    length = directory[offset]
                    if length == 0:
                        # Records do not cross sectors; the rest is padding.
                        offset = (offset // SECTOR_BYTES + 1) * SECTOR_BYTES
                        continue
                    record = directory[offset : offset + length]
                    offset += length
                    if len(record) < 34:
                        break
                    name_length = record[32]
                    raw_name = record[33 : 33 + name_length]
                    if raw_name in (bytes([0]), bytes([1])):  # "." and ".."
                        continue
                    name = raw_name.decode("ascii", errors="replace").split(";")[0].rstrip(".")
                    first = int.from_bytes(record[2:6], "little")
                    data_length = int.from_bytes(record[10:14], "little")
                    path = f"{prefix}/{name}" if prefix else name
                    if record[25] & 0x02:
                        pending.append((path, first, data_length))
                    elif data_length > 0:
                        found.append((path, first, (data_length + SECTOR_BYTES - 1) // SECTOR_BYTES))
    except OSError:
        return []
    return sorted(found, key=lambda item: item[1])


def files_missing_sectors(
    files: list[tuple[str, int, int]], ranges: list[tuple[int, int]]
) -> list[tuple[str, int]]:
    """Which files the given sector ranges fall in, with how many sectors each lost."""
    lost: dict[str, int] = {}
    for start, length in ranges:
        end = start + length
        for path, first, count in files:
            overlap = min(end, first + count) - max(start, first)
            if overlap > 0:
                lost[path] = lost.get(path, 0) + overlap
    return sorted(lost.items(), key=lambda item: -item[1])


# ---- what a rip from an imperfect image lost, and keeping the image for later

# In a job's rescue folder: the image is being kept so that a later attempt,
# with the disc cleaned or in another drive, can fill in what is missing.
KEEP_MARKER = "keep.json"
# In a job's logs folder (which outlives the staged files): what the rip lost.
GAPS_RECORD = "rip_gaps.json"
# In a job's logs folder: the earlier job whose kept image this one took over.
REPLACES_RECORD = "rescue_replaces.json"

_CORRUPT_SOURCE = re.compile(r'^MSG:4004,[^\n]*corrupt or invalid[^\n]*,"([^"\n]+)","(\d+)(?:-(\d+))?"\s*$', re.M)
# A VOB is a few percent larger than the same streams in an MKV.
VOB_OVERHEAD = 1.02
_TITLE_VOB = re.compile(r"VIDEO_TS/VTS_(\d\d)_([1-9])\.VOB")


def corrupt_spots(makemkv_log: str, join_bytes: int = 1048576) -> list[tuple[str, int, int]]:
    """
    The stretches of its source MakeMKV said were corrupt while ripping, as
    (file, first byte, byte after the last), nearby reports joined into one.

    These are the unread sectors that mattered: zeros in the image that fell
    inside a title being ripped. MakeMKV says nothing about zeros in files it
    did not read, and it reports the same stretch several times over.
    """
    by_file: dict[str, list[tuple[int, int]]] = {}
    for name, first, last in _CORRUPT_SOURCE.findall(makemkv_log or ""):
        start = int(first)
        end = int(last) if last else start + SECTOR_BYTES
        by_file.setdefault(name.lstrip("/").upper(), []).append((start, max(end, start + 1)))
    spots: list[tuple[str, int, int]] = []
    for name in sorted(by_file):
        merged: list[list[int]] = []
        for start, end in sorted(by_file[name]):
            if merged and start <= merged[-1][1] + join_bytes:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        spots.extend((name, start, end) for start, end in merged)
    return spots


def spot_seconds(
    spot: tuple[str, int, int],
    files: list[tuple[str, int, int]],
    title_seconds: float | None,
    title_bytes: int | None,
) -> float | None:
    """
    Roughly how far into the ripped title a corrupt spot falls, or None when
    that cannot be said.

    A DVD film is one title set's VOB files played end to end, and MakeMKV
    gives its offsets along that run, so the share of the way through the
    bytes is close to the share of the way through the running time. That only
    holds when the title is most of the title set; a set of episodes, or a
    film sharing its set with long extras, gets no estimate rather than a
    wrong one.

    The share is taken of the ripped file's size, plus the 2% or so a VOB
    spends on packaging that an MKV does not, rather than of the title set's:
    the set also holds whatever is not the film. Checked against Brother Bear
    2, where the picture really does skip at 29:46, 30:29 and 30:38: this
    gives 29:37, 30:20 and 30:30, and the title set's size gave 27 and 28 min.
    """
    match = _TITLE_VOB.fullmatch(spot[0].upper())
    if not match or not title_seconds or not title_bytes:
        return None
    title_set, part = match.group(1), int(match.group(2))
    parts: dict[int, int] = {}
    for path, _start, sectors in files:
        found = _TITLE_VOB.fullmatch(path.upper())
        if found and found.group(1) == title_set:
            parts[int(found.group(2))] = int(sectors) * SECTOR_BYTES
    total = sum(parts.values())
    if not total or not 0.6 * total <= title_bytes <= 1.1 * total:
        return None
    position = sum(size for number, size in parts.items() if number < part) + spot[1]
    if position >= total:
        return None
    return min(position / (title_bytes * VOB_OVERHEAD), 1.0) * float(title_seconds)


def lost_seconds(lost_bytes: int, ripped_seconds: float | None, ripped_bytes: int | None) -> float | None:
    """
    Roughly how much playing time a gap of that many bytes is, at the average
    rate of what was ripped. None when that rate is not known.

    Brother Bear 2's gaps of 204, 176 and 222 KB come out at 0.22, 0.19 and
    0.24 s by this; the file is missing 0.22, 0.22 and 0.17 s of picture
    there. A player may show damage for longer than is missing, up to the
    next complete picture, about half a second on a DVD.
    """
    if not ripped_seconds or not ripped_bytes or lost_bytes <= 0:
        return None
    return lost_bytes / (ripped_bytes / float(ripped_seconds))
