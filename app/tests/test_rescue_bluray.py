"""
Rescuing a Blu-ray: the disc is copied as its files, not as an image.

MakeMKV would not open a sector image of Dumbo (2026-12-06) and did open a
folder of the same files with the discatt.dat from its own backup beside them.
Nothing here touches a real drive: the disc is a fake, or a folder of ordinary
files standing in for one.
"""

import dataclasses
import platform
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rescue, rip  # noqa: E402
from autorippr.rescue import SECTOR_BYTES, FileLayout, RescueOptions, rescue_disc  # noqa: E402
from autorippr.rip import RipError  # noqa: E402
from test_rescue import FakeDisc, sector_bytes  # noqa: E402
from test_rescue_rip import DISC, RescueRipBase  # noqa: E402

# Sizes that are not whole sectors, as most files on a disc are not.
FILES = [
    ("AACS/Unit_Key_RO.inf", 3000),
    ("BDMV/index.bdmv", 100),
    ("BDMV/PLAYLIST/00001.mpls", 2048),
    ("BDMV/STREAM/00001.m2ts", 40 * SECTOR_BYTES + 5),
    ("BDMV/STREAM/00002.m2ts", 300 * SECTOR_BYTES),
]


class FakeFilesDisc(FakeDisc):
    """A FakeDisc whose sectors are the files of a layout laid end to end."""

    def __init__(self, files=FILES, **kwargs):
        self.layout = FileLayout(files)
        super().__init__(self.layout.total_sectors, **kwargs)


def expected_file(layout: FileLayout, path: str, zeroed=()) -> bytes:
    for name, first, count in layout.spans():
        if name == path:
            size = dict(layout.files)[path]
            data = b"".join(bytes(SECTOR_BYTES) if s in zeroed else sector_bytes(s) for s in range(first, first + count))
            return data[:size]
    raise KeyError(path)


class FileLayoutTests(unittest.TestCase):
    def test_every_file_takes_whole_sectors(self) -> None:
        layout = FileLayout(FILES)
        self.assertEqual(layout.total_sectors, 2 + 1 + 1 + 41 + 300)
        self.assertEqual(layout.spans()[3], ("BDMV/STREAM/00001.m2ts", 4, 41))

    def test_a_run_of_sectors_can_cross_from_one_file_into_the_next(self) -> None:
        layout = FileLayout(FILES)
        self.assertEqual(layout.pieces(1, 4), [(0, 1, 1), (1, 0, 1), (2, 0, 1), (3, 0, 1)])
        self.assertEqual(layout.pieces(44, 3), [(3, 40, 1), (4, 0, 2)])

    def test_an_empty_file_is_kept_and_takes_no_sectors(self) -> None:
        layout = FileLayout([("a", 0), ("b", 10)])
        self.assertEqual(layout.total_sectors, 1)
        self.assertEqual(layout.pieces(0, 1), [(1, 0, 1)])

    def test_sectors_outside_the_disc_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            FileLayout(FILES).pieces(340, 10)

    def test_the_streams_are_listed_last(self) -> None:
        # MakeMKV cannot open the copy without the small files, so they are
        # read before a drive that is failing has spent itself on the film.
        with tempfile.TemporaryDirectory() as tmp:
            for path, size in reversed(FILES):
                target = Path(tmp).joinpath(*path.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(bytes(size))
            layout = rescue.disc_file_layout(tmp)
        self.assertEqual(layout.files, FILES)

    def test_a_drive_showing_nothing_is_a_lost_disc_not_bad_sectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(rescue.DeviceGone):
                rescue.disc_file_layout(Path(tmp) / "not-there")


class CopyAsFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name) / "disc"
        self.map = Path(self._tmp.name) / "disc.map.json"
        self.options = RescueOptions(block_sectors=8, skip_sectors=16, max_skip_sectors=64, retry_passes=2)

    def copy(self, device, **kwargs):
        return rescue_disc(device, self.folder, self.map, options=self.options, layout=device.layout, **kwargs)

    def assert_files_match(self, layout: FileLayout, zeroed=()) -> None:
        for path, size in layout.files:
            got = self.folder.joinpath(*path.split("/")).read_bytes()
            self.assertEqual(len(got), size, path)
            self.assertEqual(got, expected_file(layout, path, zeroed), path)

    def test_the_copy_is_the_files_at_their_own_sizes(self) -> None:
        device = FakeFilesDisc()
        result = self.copy(device)
        self.assertTrue(result.complete)
        self.assertEqual(result.good_fraction, 1.0)
        self.assert_files_match(device.layout)

    def test_an_unreadable_stretch_costs_those_sectors_and_no_others(self) -> None:
        bad = set(range(100, 110))
        device = FakeFilesDisc(bad=bad)
        result = self.copy(device)
        self.assertEqual(result.bad_sectors, 10)
        self.assert_files_match(device.layout, zeroed=bad)

    def test_a_dropout_is_waited_out_and_nothing_is_written_off(self) -> None:
        device = FakeFilesDisc(drop_at={60})
        self.options.dropouts_per_spot = 2
        result = self.copy(device, wait_for_disc=lambda: None)
        self.assertEqual((result.bad_sectors, result.dropouts), (0, 1))
        self.assert_files_match(device.layout)

    def test_a_second_run_reads_only_what_is_missing(self) -> None:
        bad = set(range(100, 110))
        self.copy(FakeFilesDisc(bad=bad))
        better_drive = FakeFilesDisc()
        result = self.copy(better_drive)
        self.assertEqual(better_drive.sectors_read(), bad)
        self.assertEqual(result.bad_sectors, 0)
        self.assert_files_match(better_drive.layout)

    def test_a_disc_with_other_files_starts_again_and_leaves_none_of_the_old(self) -> None:
        self.copy(FakeFilesDisc())
        other = FakeFilesDisc(files=[("BDMV/index.bdmv", 100), ("BDMV/STREAM/00009.m2ts", 344 * SECTOR_BYTES - 52)])
        # Same number of sectors, so only the files tell the discs apart.
        self.assertEqual(other.layout.total_sectors, FileLayout(FILES).total_sectors)
        self.copy(other)
        self.assertEqual(len(other.sectors_read()), other.layout.total_sectors)
        self.assertFalse((self.folder / "BDMV" / "STREAM" / "00001.m2ts").exists())
        self.assert_files_match(other.layout)

    def test_a_map_of_an_image_is_not_taken_for_a_map_of_files(self) -> None:
        total = FileLayout(FILES).total_sectors
        rescue_disc(FakeDisc(total), Path(self._tmp.name) / "disc.iso", self.map, options=self.options)
        self.folder.mkdir()
        device = FakeFilesDisc()
        self.copy(device)
        self.assertEqual(len(device.sectors_read()), total)
        self.assert_files_match(device.layout)


@unittest.skipUnless(platform.system().lower() == "windows", "reads files through the Win32 calls")
class ReadingFilesThroughTheFilesystemTests(unittest.TestCase):
    """An ordinary folder standing in for the disc: same calls, no drive."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.source = Path(self._tmp.name) / "source"
        self.contents = {
            "AACS/MKB_RO.inf": bytes(range(256)) * 20,
            "BDMV/index.bdmv": b"INDX0200" + bytes(92),
            "BDMV/BACKUP/empty.bin": b"",
            # Over a megabyte, so it is read without the system cache.
            "BDMV/STREAM/00001.m2ts": b"".join(sector_bytes(n) for n in range(700)) + b"tail!",
        }
        for path, data in self.contents.items():
            target = self.source.joinpath(*path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def test_the_copy_matches_the_files_byte_for_byte(self) -> None:
        device = rescue.WindowsDiscFiles(self.source)
        self.addCleanup(device.close)
        folder = Path(self._tmp.name) / "copy"
        result = rescue_disc(device, folder, Path(self._tmp.name) / "map.json", layout=device.layout)
        self.assertEqual(result.good_fraction, 1.0)
        for path, data in self.contents.items():
            self.assertEqual(folder.joinpath(*path.split("/")).read_bytes(), data, path)

    def test_a_block_is_padded_to_whole_sectors_past_the_end_of_a_file(self) -> None:
        device = rescue.WindowsDiscFiles(self.source)
        self.addCleanup(device.close)
        everything = device.read(0, device.total_sectors())
        self.assertEqual(len(everything), device.total_sectors() * SECTOR_BYTES)
        self.assertTrue(everything.rstrip(bytes(1)).endswith(b"tail!"))

    def test_the_folder_going_away_is_a_lost_disc(self) -> None:
        device = rescue.WindowsDiscFiles(self.source)
        device.close()
        gone = self.source.with_name("moved")
        self.source.rename(gone)
        with self.assertRaises(rescue.DeviceGone):
            device.read(0, 1)
        with self.assertRaises(rescue.DeviceGone):
            device.reopen()

    def test_different_files_after_a_dropout_are_not_carried_on_from(self) -> None:
        device = rescue.WindowsDiscFiles(self.source)
        self.addCleanup(device.close)
        (self.source / "BDMV" / "index.bdmv").write_bytes(bytes(5))
        with self.assertRaises(rescue.ReadError):
            device.reopen()


class RescueBlurayTests(RescueRipBase):
    def fetched(self, works=True):
        def fetch(conn, cfg, job_id, letter, destination):
            self.fetches.append(letter)
            if works:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"attributes")
            return works

        return fetch

    def rescue(self, device, fetch_works=True, identity=DISC, **kwargs):
        self.fetches: list[str] = []
        with patch.object(rip.rescue, "WindowsDiscFiles", return_value=device) as opened, patch.object(
            rip, "_disc_identity", return_value=identity
        ), patch.object(rip.platform, "system", return_value="Windows"), patch.object(
            rip, "_wait_for_disc"
        ), patch.object(rip, "_fetch_disc_attributes", side_effect=self.fetched(fetch_works)):
            source = rip._rescue_bluray(self.conn, self.cfg, self.job_id, "D:", self.rescue_dir, **kwargs)
        self.opened = opened
        return source

    def test_the_source_is_a_folder_of_the_files_with_the_attributes_beside_them(self) -> None:
        device = FakeFilesDisc()
        source = self.rescue(device, after_failure=RipError("The rip made no progress for 15 minutes"))
        folder = self.rescue_dir / "disc"
        self.assertEqual(source, rip.RescueSource(spec=f"file:{folder}", disc=DISC))
        self.assertEqual((folder / "discatt.dat").read_bytes(), b"attributes")
        self.assertEqual((folder / "BDMV" / "index.bdmv").stat().st_size, 100)
        self.assertEqual(self.opened.call_args.args, ("D:\\",))
        self.assertEqual(self.fetches, ["D:"])
        log = self.job_log()
        self.assertIn("Switching to a rescue copy", log)
        self.assertIn("Disc image finished: 100.000% of the disc read", log)

    def test_the_log_names_the_files_the_unread_sectors_are_in(self) -> None:
        self.rescue(FakeFilesDisc(bad={100, 101}))
        self.assertIn("The unread sectors are in: BDMV/STREAM/00002.m2ts (0.0 MB).", self.job_log())

    def test_too_much_unread_stops_and_resume_reads_only_the_rest(self) -> None:
        bad = set(range(100, 160))
        with self.assertRaises(RipError) as caught:
            self.rescue(FakeFilesDisc(bad=bad))
        self.assertIn("Press Resume", str(caught.exception))
        better_drive = FakeFilesDisc()
        self.assertIsNotNone(self.rescue(better_drive))
        self.assertEqual(better_drive.sectors_read(), bad)
        # MakeMKV was asked for the attributes once, not again on Resume.
        self.assertEqual(self.fetches, [])

    def test_a_finished_copy_is_used_without_the_drive(self) -> None:
        self.rescue(FakeFilesDisc())
        source = self.rescue(None)
        self.assertEqual(source.spec, f"file:{self.rescue_dir / 'disc'}")
        self.opened.assert_not_called()
        self.assertIn("the drive is not needed", self.job_log())

    def test_when_makemkv_cannot_open_the_disc_the_copy_is_made_and_kept(self) -> None:
        with self.assertRaises(RipError) as caught:
            self.rescue(FakeFilesDisc(), fetch_works=False)
        self.assertIn("press Resume", str(caught.exception))
        # Asked before the copy, and again after it.
        self.assertEqual(self.fetches, ["D:", "D:"])
        again = FakeFilesDisc()
        source = self.rescue(again)
        self.assertIsNotNone(source)
        self.assertEqual(again.sectors_read(), set())
        self.assertTrue((self.rescue_dir / "disc" / "discatt.dat").is_file())

    def test_a_different_disc_does_not_inherit_the_attributes(self) -> None:
        self.rescue(FakeFilesDisc())
        other = FakeFilesDisc(files=[("BDMV/index.bdmv", 100), ("BDMV/STREAM/00009.m2ts", 9000)])
        with self.assertRaises(RipError):
            self.rescue(other, fetch_works=False, identity={"volume_serial": 7, "volume_label": "OTHER"})
        self.assertFalse((self.rescue_dir / "disc" / "discatt.dat").exists())

    def test_a_disc_with_no_bdmv_folder_is_left_to_the_ordinary_rip(self) -> None:
        self.assertIsNone(self.rescue(FakeFilesDisc(files=[("VIDEO_TS/VIDEO_TS.IFO", 4096)])))

    def test_a_blu_ray_larger_than_any_dvd_is_copied(self) -> None:
        # The image path turns these away; this one must not.
        with patch.object(rip, "RESCUE_MAX_DISC_BYTES", 1000):
            self.assertIsNotNone(self.rescue(FakeFilesDisc()))

    def test_a_folder_copy_is_removed_after_a_rip_with_nothing_missing(self) -> None:
        self.rescue(FakeFilesDisc())
        (self.rescue_dir / rip.RESCUE_RIPPED_FLAG).write_text("")
        rip._settle_rescue_image(self.conn, self.cfg, self.job_id, self.job_root, self.logs, "Copy complete.", [])
        self.assertFalse((self.rescue_dir / "disc").exists())

    def test_a_folder_copy_is_kept_when_the_rip_has_gaps(self) -> None:
        self.rescue(FakeFilesDisc(bad={100}))
        (self.rescue_dir / rip.RESCUE_RIPPED_FLAG).write_text("")
        log = 'MSG:4004,0,3,"x","Source file %1 is corrupt or invalid at offset %2","/BDMV/STREAM/00002.m2ts","112640"\n'
        rip._settle_rescue_image(self.conn, self.cfg, self.job_id, self.job_root, self.logs, log, [])
        self.assertTrue((self.rescue_dir / "disc" / "BDMV" / "index.bdmv").is_file())
        self.assertTrue((self.rescue_dir / rescue.KEEP_MARKER).is_file())
        self.assertIn("in 00002.M2TS", self.job_log())


class DiscAttributesTests(RescueRipBase):
    DRIVES = (
        'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03","Newsies","D:"\n'
        'DRV:1,256,999,0,"","",""\n'
    )

    def test_makemkv_numbers_the_drive_with_this_letter(self) -> None:
        self.assertEqual(rip._makemkv_disc_number(self.DRIVES, "D:"), 0)
        self.assertEqual(rip._makemkv_disc_number(self.DRIVES.replace("DRV:0", "DRV:3"), "d:\\"), 3)
        self.assertIsNone(rip._makemkv_disc_number(self.DRIVES, "E:"))

    def fetch(self, writes: bytes | None):
        makemkv = self.root / "makemkvcon64.exe"
        makemkv.write_bytes(b"")
        self.cfg = dataclasses.replace(self.cfg, makemkv_path=str(makemkv))
        test = self
        test.commands = []

        class Backup:
            def __init__(self, command, **kwargs):
                test.commands.append(command)
                self.terminated = False
                test.backup = self
                if writes is not None:
                    (Path(command[-1]) / "discatt.dat").write_bytes(writes)
                    # What it would go on to do if it were left running.
                    (Path(command[-1]) / "BDMV").mkdir()

            def poll(self):
                return 0 if (self.terminated or writes is None) else None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return 0

        listing = type("Listing", (), {"stdout": self.DRIVES})()
        destination = self.rescue_dir / "discatt.dat"
        with patch.object(rip.subprocess, "run", return_value=listing), patch.object(
            rip.subprocess, "Popen", Backup
        ), patch.object(rip.time, "sleep"):
            return rip._fetch_disc_attributes(self.conn, self.cfg, self.job_id, "D:", destination), destination

    def test_the_backup_is_stopped_as_soon_as_the_file_is_written(self) -> None:
        ok, destination = self.fetch(b"x" * 1383)
        self.assertTrue(ok)
        self.assertEqual(destination.stat().st_size, 1383)
        self.assertTrue(self.backup.terminated)
        # By number, left encrypted: `backup` refuses dev:, and nothing here decrypts.
        self.assertEqual(self.commands[0][1:4], ["-r", "backup", "disc:0"])
        self.assertNotIn("--decrypt", self.commands[0])
        self.assertEqual([p.name for p in self.rescue_dir.iterdir()], ["discatt.dat"])

    def test_makemkv_giving_up_on_the_disc_is_not_an_error(self) -> None:
        ok, destination = self.fetch(None)
        self.assertFalse(ok)
        self.assertFalse(destination.exists())

    def test_a_cancelled_job_stops_it(self) -> None:
        from autorippr.state import transition_job

        transition_job(self.conn, self.job_id, "error")
        self.conn.commit()
        with self.assertRaises(RipError):
            self.fetch(b"x")
        self.assertTrue(self.backup.terminated)


if __name__ == "__main__":
    unittest.main()
