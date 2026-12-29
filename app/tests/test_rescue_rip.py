"""
Rescue imaging as part of a rip: when it is used, and what happens around it.
"""

import dataclasses
import itertools
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rescue, rip  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.rip import RipError  # noqa: E402
from autorippr.state import create_job, transition_job  # noqa: E402
from test_rescue import FakeDisc  # noqa: E402
from test_single_episode import build_config  # noqa: E402

DISC = {"volume_serial": 1988425814, "volume_label": "BROTHER_BEAR"}
COULD_NOT_OPEN = "MakeMKV could not open the disc. Check that a disc is loaded, readable, and fully spun up."


class RescueRipBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg = build_config(self.root)
        self.conn = open_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        self.job_id = create_job(self.conn, disc_label="BROTHER_BEAR", media_type="movie", optical_drive="D:")
        transition_job(self.conn, self.job_id, "ripping")
        self.conn.commit()
        self.job_root = self.root / "jobs" / self.job_id
        self.out = self.job_root / "rip_output"
        self.logs = self.job_root / "logs"
        self.rescue_dir = self.job_root / "rescue"
        for folder in (self.out, self.logs):
            folder.mkdir(parents=True)

    def job_log(self) -> str:
        rows = self.conn.execute("SELECT message FROM job_logs WHERE job_id = ? ORDER BY rowid", (self.job_id,))
        return "\n".join(str(r["message"]) for r in rows)


class WhenRescueIsUsedTests(RescueRipBase):
    def rip_disc(self, mode: str, drive_result, image_result=("made",), on_drive=None, bluray=True):
        """
        Run _rip_disc with the two halves faked. drive_result / the image rip
        are either a return value or an exception to raise.
        """
        self.cfg = dataclasses.replace(self.cfg, rescue_mode=mode)
        calls: list[tuple[str, bool]] = []
        image_path = self.rescue_dir / "disc.iso"

        def rip_from_source(conn, cfg, job_id, source_spec, *args, from_image=False, **kwargs):
            calls.append((source_spec, from_image))
            if from_image:
                return ("image log", {0: {}})
            if isinstance(drive_result, Exception):
                raise drive_result
            return drive_result

        def rescue_bluray(conn, cfg, job_id, optical_drive, rescue_dir, *, after_failure=None):
            calls.append(("copy-files", True))
            return rip.RescueSource(spec=f"file:{rescue_dir / 'disc'}", disc=DISC)

        def make_image(*args, **kwargs):
            calls.append(("make-image", True))
            if image_result is None:
                return None
            self.rescue_dir.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(b"image")
            return image_path, DISC

        # Never the real drive: it may be in the middle of somebody's rip.
        with patch.object(rip, "_rip_from_source", side_effect=rip_from_source), patch.object(
            rip, "_make_rescue_image", side_effect=make_image
        ), patch.object(rip, "_disc_kind_on_drive", return_value=on_drive), patch.dict(
            rip.RESCUE_STRATEGIES, {"dvd": rip._rescue_dvd, **({"bluray": rescue_bluray} if bluray else {})}, clear=True
        ):
            result = rip._rip_disc(
                self.conn, self.cfg, self.job_id, "D:", 0, self.job_root, self.out, self.logs, self.logs / "makemkv.log"
            )
        return result, calls

    def test_off_never_images(self) -> None:
        with self.assertRaises(RipError):
            self.rip_disc("off", RipError(COULD_NOT_OPEN))

    def test_auto_leaves_a_working_drive_alone(self) -> None:
        result, calls = self.rip_disc("auto", ("drive log", {1: {}}))
        self.assertEqual(result[0], "drive log")
        self.assertEqual(calls, [("dev:D:", False)])

    def test_auto_images_after_the_drive_fails(self) -> None:
        result, calls = self.rip_disc("auto", RipError(COULD_NOT_OPEN))
        self.assertEqual(result[0], "image log")
        image = self.rescue_dir / "disc.iso"
        self.assertEqual(calls, [("dev:D:", False), ("make-image", True), (f"iso:{image}", True)])
        # Left, flagged, for the step that knows what the rip lost
        # (test_rescue_keep): deleted if nothing, kept if the film has gaps.
        self.assertTrue((self.rescue_dir / rip.RESCUE_RIPPED_FLAG).is_file())

    def test_auto_does_not_image_a_cancelled_job(self) -> None:
        with self.assertRaises(RipError):
            self.rip_disc("auto", RipError(f"Rip cancelled or no longer active for job {self.job_id}."))

    def test_auto_does_not_image_for_a_failure_reading_again_cannot_fix(self) -> None:
        for message in (
            "Not enough space in C:\\staging: this disc needs about 9 GB",
            "No disc detected in D:. Insert a disc and start the job again.",
            "This functionality is shareware; evaluation period has expired",
        ):
            with self.subTest(message=message), self.assertRaises(RipError):
                self.rip_disc("auto", RipError(message))

    def test_auto_reports_the_drive_failure_when_imaging_does_not_apply(self) -> None:
        with self.assertRaises(RipError) as caught:
            self.rip_disc("auto", RipError(COULD_NOT_OPEN), image_result=None)
        self.assertIn("could not open the disc", str(caught.exception))

    def test_auto_goes_straight_back_to_an_image_it_started(self) -> None:
        self.rescue_dir.mkdir(parents=True)
        (self.rescue_dir / "disc.iso").write_bytes(b"part")
        (self.rescue_dir / "disc.map.json").write_text("{}")
        _, calls = self.rip_disc("auto", RipError("the drive must not be tried first"))
        self.assertEqual(calls[0], ("make-image", True))

    def test_always_images_first(self) -> None:
        _, calls = self.rip_disc("always", RipError("the drive must not be tried first"))
        self.assertEqual([c[0] for c in calls][0], "make-image")

    def test_always_rips_a_blu_ray_from_the_drive(self) -> None:
        result, calls = self.rip_disc("always", ("drive log", {1: {}}), image_result=None)
        self.assertEqual(result[0], "drive log")
        self.assertEqual(calls, [("make-image", True), ("dev:D:", False)])

    def scanned_as(self, code: int, name: str) -> None:
        (self.logs / "makemkv_disc_info.log").write_text(
            f'STDOUT:\nMSG:1005,0,1,"MakeMKV started"\nCINFO:1,{code},"{name}"\nCINFO:2,0,"Dumbo"\nTCOUNT:10\n',
            encoding="utf-8",
        )

    def test_the_scan_says_what_kind_of_disc_it_is(self) -> None:
        self.assertIsNone(rip._scanned_disc_kind(self.logs))
        self.scanned_as(6209, "Blu-ray disc")
        self.assertEqual(rip._scanned_disc_kind(self.logs), "bluray")
        # The code, not the words: MakeMKV translates the words.
        self.scanned_as(6206, "DVD-Disc")
        self.assertEqual(rip._scanned_disc_kind(self.logs), "dvd")

    def test_auto_copies_the_files_of_a_blu_ray(self) -> None:
        # Dumbo: an image of a Blu-ray does not open in MakeMKV; a folder of
        # its files does.
        self.scanned_as(6209, "Blu-ray disc")
        result, calls = self.rip_disc("auto", RipError(COULD_NOT_OPEN))
        self.assertEqual(result[0], "image log")
        self.assertEqual(
            calls, [("dev:D:", False), ("copy-files", True), (f"file:{self.rescue_dir / 'disc'}", True)]
        )

    def test_always_tells_a_blu_ray_from_the_disc_when_nothing_has_scanned_it(self) -> None:
        _, calls = self.rip_disc("always", RipError("the drive must not be tried first"), on_drive="bluray")
        self.assertEqual(calls[0], ("copy-files", True))

    def test_a_copy_already_started_says_what_kind_of_disc_it_is(self) -> None:
        # The scan log is rewritten from the copy and can be missing; the
        # copy in the job's folder cannot be mistaken.
        (self.rescue_dir / "disc").mkdir(parents=True)
        (self.rescue_dir / "disc.map.json").write_text("{}")
        _, calls = self.rip_disc("auto", RipError("the drive must not be tried first"))
        self.assertEqual(calls[0], ("copy-files", True))

    def test_a_kind_nothing_can_rescue_stops_at_once(self) -> None:
        self.scanned_as(6209, "Blu-ray disc")
        with self.assertRaises(RipError) as caught:
            self.rip_disc("auto", RipError(COULD_NOT_OPEN), bluray=False)
        self.assertIn("could not open the disc", str(caught.exception))
        self.assertIn("no way to help with a Blu-ray", self.job_log())

    def test_auto_still_images_a_disc_scanned_as_a_dvd(self) -> None:
        self.scanned_as(6206, "DVD disc")
        _, calls = self.rip_disc("auto", RipError(COULD_NOT_OPEN))
        self.assertIn(("make-image", True), calls)


class MakeRescueImageTests(RescueRipBase):
    def make_image(self, device, identity=DISC, **kwargs):
        with patch.object(rip.rescue, "WindowsDiscDevice", return_value=device) as opened, patch.object(
            rip, "_disc_identity", return_value=identity
        ), patch.object(rip.platform, "system", return_value="Windows"), patch.object(rip, "_wait_for_disc"):
            made = rip._make_rescue_image(self.conn, self.cfg, self.job_id, "D:", self.rescue_dir, **kwargs)
        self.opened = opened
        return made

    def test_a_readable_disc_becomes_an_image(self) -> None:
        image, disc = self.make_image(FakeDisc(2000))
        self.assertEqual(image.stat().st_size, 2000 * rescue.SECTOR_BYTES)
        self.assertEqual(disc, DISC)
        self.assertIn("Disc image finished: 100.000% of the disc read", self.job_log())

    def test_a_few_bad_sectors_are_reported_and_the_image_is_still_used(self) -> None:
        made = self.make_image(FakeDisc(20000, bad={700, 701}))
        self.assertIsNotNone(made)
        self.assertIn("2 sector(s) (0.0 MB) not read;", self.job_log())

    def test_time_running_out_on_a_little_damage_still_rips_the_image(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_settle_minutes=1)
        clock = itertools.count()
        with patch.object(rescue.time, "monotonic", side_effect=lambda: float(next(clock)) * 10.0):
            made = self.make_image(FakeDisc(200000, bad=range(700, 760)))
        self.assertIsNotNone(made)
        self.assertIn("not yet tried to the end", self.job_log())

    def test_the_log_names_the_files_the_unread_sectors_are_in(self) -> None:
        from test_rescue import dvd_image

        source = dvd_image(self.root / "source.iso", [(b"VTS_06_1.VOB;1", 100, 30000 * rescue.SECTOR_BYTES)])
        content = source.read_bytes()

        class DvdDisc(FakeDisc):
            def read(self, sector, count):
                super().read(sector, count)
                chunk = content[sector * rescue.SECTOR_BYTES : (sector + count) * rescue.SECTOR_BYTES]
                return chunk.ljust(count * rescue.SECTOR_BYTES, bytes(1))

        self.make_image(DvdDisc(40000, bad=range(5000, 5100)))
        self.assertIn("The unread sectors are in: VIDEO_TS/VTS_06_1.VOB (0.2 MB).", self.job_log())

    def test_too_much_unread_stops_the_job_and_says_how_to_go_on(self) -> None:
        with self.assertRaises(RipError) as caught:
            self.make_image(FakeDisc(2000, bad=range(500, 700)))
        self.assertIn("Press Resume", str(caught.exception))
        self.assertIn("different drive", str(caught.exception))
        # What was read is still there for the next attempt.
        self.assertTrue((self.rescue_dir / "disc.iso").is_file())

    def test_resume_reads_only_what_is_missing(self) -> None:
        with self.assertRaises(RipError):
            self.make_image(FakeDisc(2000, bad=range(500, 700)))
        better_drive = FakeDisc(2000)
        made = self.make_image(better_drive)
        self.assertIsNotNone(made)
        self.assertEqual(better_drive.sectors_read(), set(range(500, 700)))
        self.assertIn("Resuming the disc image", self.job_log())

    def test_a_complete_image_is_used_without_touching_the_drive(self) -> None:
        self.make_image(FakeDisc(2000))
        made = self.make_image(FakeDisc(2000), identity=None)
        self.assertIsNotNone(made)
        self.opened.assert_not_called()
        self.assertEqual(made[1], DISC)

    def test_a_blu_ray_is_left_to_the_ordinary_rip(self) -> None:
        blu_ray = FakeDisc(25_000_000_000 // rescue.SECTOR_BYTES)
        self.assertIsNone(self.make_image(blu_ray))
        self.assertEqual(blu_ray.reads, [])
        self.assertIn("DVDs only", self.job_log())

    def test_a_copy_protected_disc_is_unlocked_by_having_makemkv_open_it(self) -> None:
        disc = FakeDisc(2000, protected=range(300, 1900))
        with patch.object(rip, "unlock_drive_with_makemkv", side_effect=lambda cfg, drive, *rest: disc.unlock()) as unlock:
            made = self.make_image(disc)
        self.assertIsNotNone(made)
        unlock.assert_called_once()
        self.assertEqual(unlock.call_args.args[1], "D:")
        self.assertIn("100.000% of the disc read", self.job_log())

    def test_a_drive_that_stays_locked_fails_the_job_and_keeps_the_image(self) -> None:
        disc = FakeDisc(2000, protected=range(300, 1900))
        with patch.object(rip, "unlock_drive_with_makemkv", return_value=False):
            with self.assertRaises(RipError) as caught:
                self.make_image(disc)
        self.assertIn("copy-protected", str(caught.exception))
        self.assertEqual(rescue.load_state(self.rescue_dir / "disc.map.json")["map"].count(rescue.BAD), 0)

    def test_the_drive_failure_that_led_here_is_logged(self) -> None:
        self.make_image(FakeDisc(2000), after_failure=RipError(COULD_NOT_OPEN))
        self.assertIn("Switching to rescue imaging", self.job_log())

    def test_no_room_for_the_image_is_said_before_reading(self) -> None:
        disc = FakeDisc(2000)
        with patch.object(rip.shutil, "disk_usage", return_value=type("U", (), {"free": 1000})()):
            with self.assertRaises(RipError) as caught:
                self.make_image(disc)
        self.assertIn("Not enough space", str(caught.exception))
        self.assertEqual(disc.reads, [])

    def test_cancelling_the_job_stops_the_copy_and_keeps_what_was_read(self) -> None:
        disc = FakeDisc(200000)
        original = disc.read
        cancelled = threading.Event()

        def read_then_cancel(sector, count):
            if sector >= 6400:
                cancelled.set()
                # Slow enough for the watching thread to notice.
                time.sleep(0.002)
            return original(sector, count)

        disc.read = read_then_cancel
        with patch.object(rip, "_job_is_still_ripping", side_effect=lambda *a: not cancelled.is_set()):
            with self.assertRaises(RipError) as caught:
                self.make_image(disc)
        self.assertIn("cancelled", str(caught.exception))
        state = rescue.load_state(self.rescue_dir / "disc.map.json")
        self.assertGreater(state["map"].count(rescue.GOOD), 6000)

    def test_progress_is_recorded_for_the_ui(self) -> None:
        rip._write_rescue_progress(
            self.conn,
            self.job_id,
            {
                "phase": "copying",
                "total_sectors": 1000,
                "good_sectors": 500,
                "bad_sectors": 2,
                "suspect_sectors": 0,
                "dropouts": 1,
                "bytes_per_second": 2097152.0,
                "eta_seconds": 5.0,
            },
        )
        row = dict(self.conn.execute("SELECT * FROM job_progress WHERE job_id = ?", (self.job_id,)).fetchone())
        self.assertEqual((row["stage"], row["kind"]), ("ripping", "rescue"))
        self.assertAlmostEqual(row["current_units"] / row["total_units"], 0.5)
        self.assertIn("50.00% read", row["detail"])
        self.assertIn("will be tried again at the end", row["detail"])
        self.assertIn("dropped out 1 time(s)", row["detail"])
        self.assertEqual(row["eta_seconds"], 5.0)

    def hard_part(self, **changes):
        snapshot = {
            "phase": "copying (reverse)",
            "total_sectors": 2_660_683,
            "good_sectors": 2_660_683 - 704,
            "bad_sectors": 0,
            "suspect_sectors": 576,
            "untried_sectors": 128,
            "dropouts": 3,
            "bytes_per_second": None,
            "eta_seconds": None,
            "settle_deadline": time.monotonic() + 17 * 60 + 20,
        }
        snapshot.update(changes)
        return rip._rescue_progress_detail(snapshot)

    def test_the_hard_part_says_how_long_it_may_take_not_an_estimate(self) -> None:
        # Brother Bear 2: "ETA 0.2 s" for twenty minutes while the drive
        # spent six minutes on each damaged block.
        detail = self.hard_part()
        self.assertIn("99.97% read", detail)
        self.assertIn("1.4 MB", detail)
        self.assertIn("the rip starts from the image in about 17 min", detail)

    def test_the_time_left_counts_down_while_a_read_is_stuck(self) -> None:
        # Nothing new comes from the worker during a blocked read; the same
        # snapshot has to read differently as the clock runs.
        self.assertIn("Time is up", self.hard_part(settle_deadline=time.monotonic() - 5))

    def test_too_little_read_does_not_promise_a_rip(self) -> None:
        detail = self.hard_part(good_sectors=2_000_000)
        self.assertIn("Resume carries on", detail)
        self.assertNotIn("the rip starts", detail)

    def test_nearly_everything_is_not_shown_as_everything(self) -> None:
        self.assertIn("99.99% read", self.hard_part(good_sectors=2_660_682))


class UnlockDriveTests(RescueRipBase):
    class FakeMakeMKV:
        def __init__(self, exits_after=None):
            self.polls = 0
            self.exits_after = exits_after
            self.terminated = False
            self.returncode = None

        def poll(self):
            self.polls += 1
            if self.terminated or (self.exits_after is not None and self.polls > self.exits_after):
                self.returncode = 0
            return self.returncode

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    def unlock(self, proc, released):
        exe = self.root / "makemkvcon64.exe"
        exe.write_text("")
        with patch.object(rip, "_resolve_makemkv_cli_path", return_value=exe), patch.object(
            rip.subprocess, "Popen", return_value=proc
        ) as started, patch.object(rip.time, "sleep"):
            result = rip.unlock_drive_with_makemkv(self.cfg, "D:", released)
        self.command = started.call_args.args[0]
        return result

    def test_makemkv_is_stopped_as_soon_as_the_drive_lets_go(self) -> None:
        answers = iter([False, False, True])
        proc = self.FakeMakeMKV()
        self.assertTrue(self.unlock(proc, lambda: next(answers)))
        self.assertTrue(proc.terminated)
        self.assertEqual(self.command[-2:], ["info", "dev:D:"])

    def test_a_drive_still_locked_when_makemkv_gives_up_is_reported(self) -> None:
        proc = self.FakeMakeMKV(exits_after=3)
        self.assertFalse(self.unlock(proc, lambda: False))
        self.assertFalse(proc.terminated)


class RipFromImageTests(RescueRipBase):
    def test_an_image_is_scanned_afresh_and_ripped_without_drive_retries(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_mode="auto")
        (self.logs / rip.DISC_SCAN_RECORD).write_text("{}")
        seen = {}

        def scan(makemkv_path, source_spec, timeout_seconds, min_title_seconds):
            seen["scan"] = source_spec
            return "TINFO", {0: {"fields": {}}}

        def rip_with_retries(**kwargs):
            seen.update(kwargs)
            return "log", 0

        with patch.object(rip, "_read_makemkv_disc_info", side_effect=scan), patch.object(
            rip, "_rip_with_retries", side_effect=rip_with_retries
        ), patch.object(rip, "_plan_title_selection", return_value=([0], {})), patch.object(
            rip, "_ensure_space_for_rip"
        ), patch.object(rip, "discover_optical_drives", return_value=[{"drive": "D:", "has_media": False}]):
            rip._rip_from_source(
                self.conn,
                self.cfg,
                self.job_id,
                "iso:C:\\x\\disc.iso",
                "D:",
                self.out,
                self.logs,
                self.logs / "makemkv.log",
                image_disc=DISC,
                from_image=True,
            )
        self.assertEqual(seen["scan"], "iso:C:\\x\\disc.iso")
        self.assertEqual(seen["source_spec"], "iso:C:\\x\\disc.iso")
        self.assertEqual((seen["drive_retries"], seen["auto_retries"], seen["optical_drive"]), (0, 0, None))
        # The drive's own scan is not trusted for the next attempt either.
        self.assertFalse((self.logs / rip.DISC_SCAN_RECORD).exists())

    def test_an_image_makemkv_cannot_open_says_what_to_do(self) -> None:
        with patch.object(rip, "_read_makemkv_disc_info", return_value=("MSG:5010 Failed to open disc", {})):
            with self.assertRaises(RipError) as caught:
                rip._scan_rescue_image(self.conn, self.cfg, self.job_id, "iso:x", self.logs)
        self.assertIn("could not read the disc image", str(caught.exception))

    def test_auto_images_as_soon_as_the_drive_cannot_be_scanned(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_mode="auto")
        with patch.object(rip, "_disc_info_for_rip", return_value={}), patch.object(
            rip, "_rip_with_retries"
        ) as ripped, patch.object(rip, "_ensure_drive_available"), patch.object(
            rip, "_disc_identity", return_value=DISC
        ):
            with self.assertRaises(RipError) as caught:
                rip._rip_from_source(
                    self.conn, self.cfg, self.job_id, "dev:D:", "D:", self.out, self.logs, self.logs / "makemkv.log"
                )
        ripped.assert_not_called()
        self.assertTrue(rip._rescue_might_help(str(caught.exception), self.logs))

    def test_with_rescue_off_a_failed_scan_still_rips_everything(self) -> None:
        with patch.object(rip, "_disc_info_for_rip", return_value={}), patch.object(
            rip, "_rip_with_retries", return_value=("log", 0)
        ) as ripped, patch.object(rip, "_plan_title_selection", return_value=(None, {})), patch.object(
            rip, "_ensure_space_for_rip"
        ), patch.object(rip, "_ensure_drive_available"), patch.object(rip, "_disc_identity", return_value=DISC):
            rip._rip_from_source(
                self.conn, self.cfg, self.job_id, "dev:D:", "D:", self.out, self.logs, self.logs / "makemkv.log"
            )
        ripped.assert_called_once()

    def test_auto_gives_the_drive_one_more_go_not_eight(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_mode="auto")
        seen = {}

        def rip_with_retries(**kwargs):
            seen.update(kwargs)
            return "log", 0

        with patch.object(rip, "_disc_info_for_rip", return_value={0: {}}), patch.object(
            rip, "_rip_with_retries", side_effect=rip_with_retries
        ), patch.object(rip, "_plan_title_selection", return_value=([0], {})), patch.object(
            rip, "_ensure_space_for_rip"
        ), patch.object(rip, "_ensure_drive_available"), patch.object(rip, "_disc_identity", return_value=DISC):
            rip._rip_from_source(
                self.conn, self.cfg, self.job_id, "dev:D:", "D:", self.out, self.logs, self.logs / "makemkv.log"
            )
        self.assertEqual(seen["drive_retries"], 1)


if __name__ == "__main__":
    unittest.main()
