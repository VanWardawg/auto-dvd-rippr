"""
Rescue imaging against a fake drive: bad sectors, dropouts, and resuming.
"""

import itertools
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rescue  # noqa: E402
from autorippr.rescue import (  # noqa: E402
    BAD,
    GOOD,
    SECTOR_BYTES,
    SUSPECT,
    SectorLocked,
    UNTRIED,
    DeviceGone,
    ReadError,
    RescueCancelled,
    RescueLocked,
    RescueMap,
    RescueOptions,
    rescue_disc,
)


def sector_bytes(number: int) -> bytes:
    """Distinct, recognisable content for each sector."""
    return (number.to_bytes(4, "little") * (SECTOR_BYTES // 4))


class FakeDisc:
    """
    A disc of `total` sectors. `bad` sectors never read. `flaky` maps a sector
    to how many reads of it fail before one succeeds. `drop_at` lists sectors
    whose first read takes the drive down until reopen().
    """

    def __init__(self, total, bad=(), flaky=None, drop_at=(), always_drop=(), protected=()):
        self.total = total
        self.bad = set(bad)
        self.flaky = dict(flaky or {})
        self.drop_at = set(drop_at)
        self.always_drop = set(always_drop)
        # Copy-protected sectors, refused until unlock() is called; a dropout
        # locks the drive again.
        self.protected = set(protected)
        self.unlocked = False
        self.unlocks = 0
        self.unlock_works = True
        self.gone = False
        self.reads: list[tuple[int, int]] = []
        self.reopens = 0

    def total_sectors(self):
        return self.total

    def read(self, sector, count):
        if self.gone:
            raise DeviceGone("no disc")
        self.reads.append((sector, count))
        wanted = range(sector, sector + count)
        # A locked drive refuses before it tries to read.
        if not self.unlocked and any(s in self.protected for s in wanted):
            raise SectorLocked("the sector is encrypted")
        for s in wanted:
            if s in self.always_drop:
                self.gone = True
                raise DeviceGone("tray open")
            if s in self.drop_at:
                self.drop_at.discard(s)
                self.gone = True
                raise DeviceGone("tray open")
        for s in wanted:
            if s in self.bad:
                raise ReadError("crc")
            if self.flaky.get(s, 0) > 0:
                self.flaky[s] -= 1
                raise ReadError("crc")
        return b"".join(sector_bytes(s) for s in wanted)

    def reopen(self):
        self.reopens += 1
        self.gone = False
        self.unlocked = False

    def unlock(self, released=None):
        self.unlocks += 1
        self.unlocked = self.unlock_works
        if released is not None:
            self.released_said = released()

    def close(self):
        pass

    def sectors_read(self) -> set[int]:
        return {s for start, count in self.reads for s in range(start, start + count)}


class RescueMapTests(unittest.TestCase):
    def test_a_new_map_is_all_untried(self) -> None:
        self.assertEqual(RescueMap(100).ranges(), [(0, 100, UNTRIED)])

    def test_marking_splits_and_merges(self) -> None:
        m = RescueMap(100)
        m.mark(10, 20, GOOD)
        self.assertEqual(m.ranges(), [(0, 10, UNTRIED), (10, 20, GOOD), (30, 70, UNTRIED)])
        m.mark(0, 10, GOOD)
        m.mark(30, 70, GOOD)
        self.assertEqual(m.ranges(), [(0, 100, GOOD)])

    def test_marking_across_several_ranges(self) -> None:
        m = RescueMap(100)
        m.mark(10, 10, GOOD)
        m.mark(40, 10, BAD)
        m.mark(5, 60, SUSPECT)
        self.assertEqual(m.ranges(), [(0, 5, UNTRIED), (5, 60, SUSPECT), (65, 35, UNTRIED)])

    def test_marks_past_the_end_are_clipped(self) -> None:
        m = RescueMap(10)
        m.mark(8, 50, GOOD)
        self.assertEqual(m.count(GOOD), 2)

    def test_round_trip(self) -> None:
        m = RescueMap(100)
        m.mark(3, 4, BAD)
        self.assertEqual(RescueMap.from_dict(m.to_dict()).ranges(), m.ranges())

    def test_a_map_with_a_hole_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            RescueMap(100, [(0, 10, GOOD), (20, 80, GOOD)])


class RescueDiscTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.image = Path(self._tmp.name) / "disc.iso"
        self.map = Path(self._tmp.name) / "disc.map.json"
        self.options = RescueOptions(block_sectors=8, skip_sectors=16, max_skip_sectors=64, retry_passes=2)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_rescue(self, device, **kwargs):
        kwargs.setdefault("options", self.options)
        return rescue_disc(device, self.image, self.map, **kwargs)

    def assert_image_matches(self, total, zeroed=()):
        data = self.image.read_bytes()
        self.assertEqual(len(data), total * SECTOR_BYTES)
        for s in range(total):
            got = data[s * SECTOR_BYTES : (s + 1) * SECTOR_BYTES]
            want = bytes(SECTOR_BYTES) if s in zeroed else sector_bytes(s)
            self.assertEqual(got, want, f"sector {s}")

    def test_a_clean_disc_is_copied_whole(self) -> None:
        result = self.run_rescue(FakeDisc(1000))
        self.assertTrue(result.complete)
        self.assertEqual((result.good_sectors, result.bad_sectors), (1000, 0))
        self.assert_image_matches(1000)

    def test_a_disc_that_is_not_a_whole_number_of_blocks(self) -> None:
        result = self.run_rescue(FakeDisc(1003))
        self.assertEqual(result.good_sectors, 1003)
        self.assert_image_matches(1003)

    def test_bad_sectors_cost_only_themselves(self) -> None:
        bad = {100, 101, 500}
        result = self.run_rescue(FakeDisc(1000, bad=bad))
        self.assertTrue(result.complete)
        self.assertEqual(result.bad_sectors, 3)
        self.assertEqual(result.good_sectors, 997)
        self.assertEqual(result.bad_ranges, [(100, 2), (500, 1)])
        self.assert_image_matches(1000, zeroed=bad)

    def test_the_first_and_last_sectors_can_be_bad(self) -> None:
        bad = {0, 999}
        result = self.run_rescue(FakeDisc(1000, bad=bad))
        self.assertEqual(result.bad_ranges, [(0, 1), (999, 1)])
        self.assert_image_matches(1000, zeroed=bad)

    def test_a_sector_that_reads_on_a_later_try_is_recovered(self) -> None:
        # Fails as part of its block, alone, and on the first retry pass.
        result = self.run_rescue(FakeDisc(1000, flaky={300: 3}))
        self.assertEqual(result.bad_sectors, 0)
        self.assert_image_matches(1000)

    def test_a_damaged_band_is_jumped_over_before_it_is_ground_through(self) -> None:
        disc = FakeDisc(4000, bad=range(1000, 1400))
        self.run_rescue(disc)
        # The end of the disc was read before the middle of the damage was.
        first_read_of = {}
        for index, (start, count) in enumerate(disc.reads):
            for s in range(start, start + count):
                first_read_of.setdefault(s, index)
        self.assertLess(first_read_of[3999], first_read_of[1200])

    def test_a_dropout_is_waited_out_and_nothing_is_lost(self) -> None:
        disc = FakeDisc(1000, drop_at={400})
        waits = []
        result = self.run_rescue(disc, wait_for_disc=lambda: waits.append(1))
        self.assertEqual(result.dropouts, 1)
        self.assertEqual(len(waits), 1)
        self.assertEqual(result.bad_sectors, 0)
        self.assert_image_matches(1000)

    def test_the_time_limit_does_not_cut_the_first_pass_short(self) -> None:
        clock = itertools.count()
        with patch.object(rescue.time, "monotonic", side_effect=lambda: float(next(clock))):
            result = self.run_rescue(
                FakeDisc(1000), options=RescueOptions(block_sectors=8, settle_budget_seconds=1.0)
            )
        self.assertEqual(result.good_sectors, 1000)

    def test_a_spot_that_keeps_dropping_the_drive_is_stepped_over(self) -> None:
        disc = FakeDisc(1000, always_drop={400})
        result = self.run_rescue(disc, wait_for_disc=lambda: None)
        self.assertTrue(result.complete)
        self.assertEqual(result.bad_ranges, [(400, 1)])
        self.assertEqual(result.good_sectors, 999)

    def test_protected_sectors_are_read_once_the_drive_is_unlocked(self) -> None:
        disc = FakeDisc(1000, protected=range(200, 900))
        result = self.run_rescue(disc, unlock=disc.unlock)
        self.assertEqual((result.good_sectors, result.bad_sectors), (1000, 0))
        self.assertEqual(disc.unlocks, 1)
        self.assertTrue(disc.released_said)
        self.assert_image_matches(1000)

    def test_a_block_is_not_called_released_because_its_first_sector_is_clear(self) -> None:
        # Sector 200 is clear; 201 onwards is protected and in the same block.
        disc = FakeDisc(1000, protected=range(201, 900))
        said = []
        original = disc.unlock

        def slow_unlock(released):
            said.append(released())  # still locked: must say so
            original()
            said.append(released())

        self.run_rescue(disc, unlock=slow_unlock)
        self.assertEqual(said, [False, True])

    def test_a_dropout_locks_the_drive_again_and_it_is_unlocked_again(self) -> None:
        disc = FakeDisc(1000, protected=range(200, 900), drop_at={500})
        result = self.run_rescue(disc, unlock=disc.unlock, wait_for_disc=lambda: None)
        self.assertEqual(result.good_sectors, 1000)
        self.assertEqual(disc.unlocks, 2)

    def test_a_dropout_straight_after_unlocking_is_not_mistaken_for_a_drive_that_stays_locked(self) -> None:
        # The first read after the unlock drops the disc; the drive comes
        # back locked and has to be unlocked a second time for the same read.
        disc = FakeDisc(1000, protected=range(200, 900), drop_at={200})
        options = RescueOptions(block_sectors=8, skip_sectors=16, max_skip_sectors=64, dropouts_per_spot=2)
        result = self.run_rescue(disc, options=options, unlock=disc.unlock, wait_for_disc=lambda: None)
        self.assertEqual(result.good_sectors, 1000)
        self.assertEqual(disc.unlocks, 2)

    def test_a_drive_that_stays_locked_stops_the_copy_without_calling_anything_bad(self) -> None:
        disc = FakeDisc(1000, protected=range(200, 900))
        disc.unlock_works = False
        with self.assertRaises(RescueLocked):
            self.run_rescue(disc, unlock=disc.unlock)
        state = rescue.load_state(self.map)["map"]
        self.assertEqual((state.count(BAD), state.count(SUSPECT)), (0, 0))
        self.assertEqual(state.count(GOOD), 200)
        self.assertEqual(disc.unlocks, 1)
        self.assertFalse(disc.released_said)

    def test_with_no_way_to_unlock_protected_sectors_stop_the_copy(self) -> None:
        with self.assertRaises(RescueLocked):
            self.run_rescue(FakeDisc(1000, protected={300}))

    def test_cancelling_saves_and_a_second_run_reads_only_the_rest(self) -> None:
        first = FakeDisc(1000)
        calls = {"n": 0}

        def stop_after_a_while() -> bool:
            calls["n"] += 1
            return calls["n"] < 40

        with self.assertRaises(RescueCancelled):
            self.run_rescue(first, should_continue=stop_after_a_while)
        done_first = first.sectors_read()
        self.assertTrue(0 < len(done_first) < 1000)

        second = FakeDisc(1000)
        result = self.run_rescue(second)
        self.assertTrue(result.complete)
        self.assertEqual(second.sectors_read() & done_first, set())
        self.assert_image_matches(1000)

    def test_a_second_drive_fills_in_what_the_first_could_not_read(self) -> None:
        self.run_rescue(FakeDisc(1000, bad=range(200, 260)))
        other_drive = FakeDisc(1000, bad={700})
        result = self.run_rescue(other_drive)
        self.assertEqual(result.bad_sectors, 0)
        # Only the gaps were asked for; sector 700 was already in the image.
        self.assertEqual(other_drive.sectors_read(), set(range(200, 260)))
        self.assert_image_matches(1000)

    def test_a_map_for_another_disc_is_not_reused(self) -> None:
        self.run_rescue(FakeDisc(1000), disc={"volume_serial": 1, "volume_label": "A"})
        other = FakeDisc(1000)
        self.run_rescue(other, disc={"volume_serial": 2, "volume_label": "B"})
        self.assertEqual(len(other.sectors_read()), 1000)

    def test_a_map_is_reused_when_the_drive_cannot_name_the_disc(self) -> None:
        self.run_rescue(FakeDisc(1000, bad={5}), disc={"volume_serial": 1, "volume_label": "A"})
        again = FakeDisc(1000, bad={5})
        self.run_rescue(again, disc=None)
        self.assertEqual(again.sectors_read(), {5})
        self.assertEqual(rescue.load_state(self.map)["disc"]["volume_label"], "A")

    def test_a_missing_image_starts_over(self) -> None:
        self.run_rescue(FakeDisc(1000))
        self.image.unlink()
        again = FakeDisc(1000)
        self.run_rescue(again)
        self.assertEqual(len(again.sectors_read()), 1000)
        self.assert_image_matches(1000)

    def test_progress_is_reported(self) -> None:
        seen = []
        self.run_rescue(
            FakeDisc(1000, bad={10}),
            options=RescueOptions(block_sectors=8, progress_every_seconds=0.0),
            on_progress=seen.append,
        )
        self.assertEqual(seen[-1]["phase"], "done")
        self.assertEqual(seen[-1]["good_sectors"], 999)
        self.assertIn("copying", {p["phase"] for p in seen})

    def test_running_out_of_time_on_the_hard_parts_leaves_the_rest_unsettled(self) -> None:
        clock = itertools.count()
        with patch.object(rescue.time, "monotonic", side_effect=lambda: float(next(clock))):
            result = self.run_rescue(
                FakeDisc(1000, bad=range(100, 300)),
                options=RescueOptions(block_sectors=8, settle_budget_seconds=50.0, retry_passes=0),
            )
        self.assertFalse(result.complete)
        self.assertGreater(result.unsettled_sectors, 0)
        state = rescue.load_state(self.map)
        self.assertGreater(state["map"].count(SUSPECT), 0)


def directory_record(name: bytes, extent: int, size: int, is_dir: bool = False) -> bytes:
    record = bytearray(33 + len(name) + (1 - len(name) % 2))
    record[0] = len(record)
    record[2:6] = extent.to_bytes(4, "little")
    record[10:14] = size.to_bytes(4, "little")
    record[25] = 0x02 if is_dir else 0x00
    record[32] = len(name)
    record[33 : 33 + len(name)] = name
    return bytes(record)


def dvd_image(path: Path, files: list[tuple[bytes, int, int]]) -> Path:
    """A minimal ISO 9660 image: root -> VIDEO_TS -> the given (name, extent, bytes)."""
    data = bytearray(40 * SECTOR_BYTES)
    root = directory_record(bytes([0]), 20, SECTOR_BYTES, True) + directory_record(bytes([1]), 20, SECTOR_BYTES, True)
    root += directory_record(b"VIDEO_TS", 21, SECTOR_BYTES, True)
    video_ts = directory_record(bytes([0]), 21, SECTOR_BYTES, True) + directory_record(bytes([1]), 20, SECTOR_BYTES, True)
    for name, extent, size in files:
        video_ts += directory_record(name, extent, size)
    pvd = bytearray(SECTOR_BYTES)
    pvd[0] = 1
    pvd[1:6] = b"CD001"
    pvd[156 : 156 + 34] = directory_record(bytes([0]), 20, SECTOR_BYTES, True)
    data[16 * SECTOR_BYTES : 17 * SECTOR_BYTES] = pvd
    data[20 * SECTOR_BYTES : 20 * SECTOR_BYTES + len(root)] = root
    data[21 * SECTOR_BYTES : 21 * SECTOR_BYTES + len(video_ts)] = video_ts
    path.write_bytes(data)
    return path


class ImageFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.image = dvd_image(
            Path(self._tmp.name) / "disc.iso",
            [
                (b"VIDEO_TS.IFO;1", 30, 3 * SECTOR_BYTES),
                (b"VTS_01_1.VOB;1", 100, 1000 * SECTOR_BYTES - 5),
                (b"VTS_02_1.VOB;1", 1100, 500 * SECTOR_BYTES),
            ],
        )

    def test_the_files_and_where_they_sit(self) -> None:
        self.assertEqual(
            rescue.image_files(self.image),
            [
                ("VIDEO_TS/VIDEO_TS.IFO", 30, 3),
                ("VIDEO_TS/VTS_01_1.VOB", 100, 1000),
                ("VIDEO_TS/VTS_02_1.VOB", 1100, 500),
            ],
        )

    def test_unread_sectors_are_charged_to_the_files_they_fall_in(self) -> None:
        files = rescue.image_files(self.image)
        # 10 sectors before the film, 50 across the join of the two files, 5 past the end.
        lost = rescue.files_missing_sectors(files, [(90, 20), (1080, 50), (1700, 5)])
        self.assertEqual(lost, [("VIDEO_TS/VTS_01_1.VOB", 30), ("VIDEO_TS/VTS_02_1.VOB", 30)])

    def test_an_image_with_no_directory_gives_nothing(self) -> None:
        blank = Path(self._tmp.name) / "blank.iso"
        blank.write_bytes(bytes(40 * SECTOR_BYTES))
        self.assertEqual(rescue.image_files(blank), [])
        self.assertEqual(rescue.image_files(Path(self._tmp.name) / "missing.iso"), [])


class ImageKindTests(unittest.TestCase):
    def build(self, root_names: list[bytes], iso9660: bool = True) -> Path:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".iso")
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        data = bytearray(32 * SECTOR_BYTES)
        if iso9660:
            pvd = bytearray(SECTOR_BYTES)
            pvd[0] = 1
            pvd[1:6] = b"CD001"
            pvd[156 + 2 : 156 + 6] = (20).to_bytes(4, "little")
            pvd[156 + 10 : 156 + 14] = (SECTOR_BYTES).to_bytes(4, "little")
            data[16 * SECTOR_BYTES : 17 * SECTOR_BYTES] = pvd
            directory = b"\x00".join(root_names) + b"\x01"
            data[20 * SECTOR_BYTES : 20 * SECTOR_BYTES + len(directory)] = directory
        else:
            data[16 * SECTOR_BYTES + 1 : 16 * SECTOR_BYTES + 6] = b"BEA01"
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)

    def test_a_dvd(self) -> None:
        self.assertIs(rescue.image_is_dvd_video(self.build([b"AUDIO_TS", b"VIDEO_TS"])), True)

    def test_a_data_disc(self) -> None:
        self.assertIs(rescue.image_is_dvd_video(self.build([b"SETUP.EXE"])), False)

    def test_a_blu_ray(self) -> None:
        self.assertIs(rescue.image_is_dvd_video(self.build([], iso9660=False)), False)

    def test_unread_sectors_give_no_answer(self) -> None:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".iso")
        self.addCleanup(lambda: Path(tmp.name).unlink(missing_ok=True))
        tmp.write(bytes(32 * SECTOR_BYTES))
        tmp.close()
        self.assertIsNone(rescue.image_is_dvd_video(Path(tmp.name)))


if __name__ == "__main__":
    unittest.main()
