"""
A drive that fails to open the disc on the first try.

The slim USB Blu-ray drive answers MakeMKV's first reads of a freshly loaded
disc with "MEDIUM ERROR:NO SEEK COMPLETE" and MakeMKV reports "Failed to open
disc". The same disc opens a minute later, but the job used to go straight to
error and sit there until someone pressed Resume.
"""

import dataclasses
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rip  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.state import create_job, transition_job  # noqa: E402
from test_single_episode import build_config  # noqa: E402


COULD_NOT_OPEN = (
    'MSG:2003,0,3,"Error \'Scsi error - MEDIUM ERROR:NO SEEK COMPLETE\' occurred while reading"\n'
    'DRV:0,2,999,0,"BD-RE MATSHITA BD-MLT UJ272","","D:"\n'
    'MSG:5010,0,0,"Failed to open disc","Failed to open disc"\n'
    "TCOUNT:0\n"
)
OPENED = 'TCOUNT:1\nTINFO:0,9,0,"1:32:00"\n'
# The Newsies Blu-ray: the film's own playlist is "skipped" and three bonus
# features are all that is listed, with success reported at the end.
DROPPED_OUT = (
    'MSG:3307,0,2,"File 00130.mpls was added as title #2"\n'
    'MSG:2003,16777216,3,"Error \'Scsi error - NOT READY:MEDIUM NOT PRESENT - TRAY OPEN\' occurred while '
    "reading '/BDMV/STREAM/00013.m2ts' at offset '0'\"\n"
    'MSG:5043,16777216,1,"Failed to decode audio/video data for title #3 - invalid mux or internal error, title skipped."\n'
    'MSG:3016,16777216,1,"Title #00100.mpls was skipped"\n'
    'MSG:5011,0,0,"Operation successfully completed"\n'
    "TCOUNT:3\n"
    'TINFO:2,9,0,"0:21:44"\n'
)
# The Mamma Mia Blu-ray, the morning after a beta key lapsed.
NOT_REGISTERED = (
    'DRV:0,2,999,12,"BD-RE MATSHITA BD-MLT UJ272 1.00 WQ94  113956","MAMMA_MIA","D:"\n'
    'MSG:5053,1544,1,"This functionality is shareware. You may evaluate it for 30 days after what '
    "you would need to purchase an activation key if you like the functionality. Do you want to "
    'start evaluation period now?"\n'
    'MSG:5010,0,0,"Failed to open disc","Failed to open disc"\n'
    "TCOUNT:0\n"
)


class DiscOpenRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = build_config(self.root)
        self.conn = open_db(self.cfg.db_path)
        self.job_id = create_job(self.conn, disc_label="PAW Patrol The Movie", media_type="movie")
        transition_job(self.conn, self.job_id, "ripping")
        self.conn.commit()
        patcher = patch.object(rip, "DISC_OPEN_RETRY_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def scan(self, *results):
        with patch.object(rip, "_read_makemkv_disc_info", side_effect=list(results)) as read:
            outcome = rip._scan_disc_with_retries(self.conn, self.cfg, self.job_id, "dev:D:", "D:")
        return outcome, read.call_count

    def test_scan_retries_until_the_disc_opens(self) -> None:
        (text, titles), calls = self.scan((COULD_NOT_OPEN, {}), (OPENED, {0: {}}))
        self.assertEqual(calls, 2)
        self.assertEqual(titles, {0: {}})

    def test_a_timed_out_scan_is_retried(self) -> None:
        (_, titles), calls = self.scan(("", {}), (OPENED, {0: {}}))
        self.assertEqual(calls, 2)
        self.assertEqual(titles, {0: {}})

    def timed_out(self, limit: int) -> tuple[str, dict]:
        return f"{rip.SCAN_TIMED_OUT_MARKER} {limit}\nCOMMAND: x\n", {}

    def limits(self, *results):
        with patch.object(rip, "_read_makemkv_disc_info", side_effect=list(results)) as read:
            outcome = rip._scan_disc_with_retries(self.conn, self.cfg, self.job_id, "dev:E:", "E:")
        return outcome, [call.kwargs["timeout_seconds"] for call in read.call_args_list]

    def logs(self) -> list[str]:
        return [r["message"] for r in self.conn.execute("SELECT message FROM job_logs WHERE job_id = ?", (self.job_id,))]

    def test_a_scan_that_runs_out_of_time_gets_longer(self) -> None:
        # Arrested Development S1 D3 needed about five minutes to open on a 1x
        # slim drive; three 300s attempts each stopped it just short.
        limit = rip._disc_scan_timeout_seconds(self.cfg, "E:")
        (_, titles), limits = self.limits(self.timed_out(limit), (OPENED, {0: {}}))
        self.assertEqual(limits, [limit, limit * 2])
        self.assertEqual(titles, {0: {}})

    def test_a_timeout_is_not_reported_as_a_disc_that_would_not_open(self) -> None:
        limit = rip._disc_scan_timeout_seconds(self.cfg, "E:")
        self.limits(self.timed_out(limit), (OPENED, {0: {}}))
        logged = " ".join(self.logs())
        self.assertIn("still running", logged)
        self.assertNotIn("could not open", logged)

    def test_two_timeouts_stop_the_scan(self) -> None:
        limit = rip._disc_scan_timeout_seconds(self.cfg, "E:")
        (text, titles), limits = self.limits(self.timed_out(limit), self.timed_out(limit * 2), (OPENED, {0: {}}))
        self.assertEqual(len(limits), 2)
        self.assertTrue(rip._scan_timed_out(text))
        self.assertEqual(titles, {})

    def test_a_timed_out_scan_is_logged_as_one(self) -> None:
        log_dir = self.root / "jobs" / self.job_id / "logs"
        log_dir.mkdir(parents=True)
        limit = rip._disc_scan_timeout_seconds(self.cfg, "E:")
        with patch.object(rip, "_separate_scan_is_wasted", return_value=False), patch.object(
            rip, "_disc_identity", return_value=None
        ), patch.object(rip, "_reusable_disc_scan", return_value=None), patch.object(
            rip, "_scan_disc_with_retries", return_value=self.timed_out(limit * 2)
        ):
            titles = rip._disc_info_for_rip(self.conn, self.cfg, self.job_id, "dev:E:", "E:", log_dir)
        self.assertEqual(titles, {})
        self.assertTrue(any(f"after {limit * 2}s" in m for m in self.logs()))
        self.assertNotIn("Disc-info scan completed.", self.logs())

    def test_the_default_limit_allows_a_slow_dvd(self) -> None:
        self.assertGreaterEqual(rip._disc_scan_timeout_seconds(self.cfg, "E:"), 600)

    def test_the_real_timeout_is_caught_and_labelled(self) -> None:
        exe = self.root / "makemkvcon64.exe"
        exe.write_bytes(b"")
        timeout = rip.subprocess.TimeoutExpired(cmd="x", timeout=5, output="PRGT:3100,0,\"Opening DVD disc\"\n")
        with patch.object(rip, "_resolve_makemkv_cli_path", return_value=exe), patch.object(
            rip.subprocess, "run", side_effect=timeout
        ):
            text, titles = rip._read_makemkv_disc_info(str(exe), "dev:E:", 5)
        self.assertTrue(rip._scan_timed_out(text))
        self.assertEqual(rip._scan_limit_seconds(text), 5)
        self.assertIn("Opening DVD disc", text)
        self.assertEqual(titles, {})

    def test_a_scan_the_drive_dropped_out_of_is_done_again(self) -> None:
        (text, titles), calls = self.scan((DROPPED_OUT, {0: {}, 1: {}, 2: {}}), (OPENED, {0: {}}))
        self.assertEqual(calls, 2)
        self.assertEqual(titles, {0: {}})
        messages = [row["message"] for row in self.conn.execute("SELECT message FROM job_logs")]
        self.assertTrue(any("lost the disc while it was being scanned" in m for m in messages))

    def test_a_scratch_does_not_make_the_list_of_titles_suspect(self) -> None:
        scratched = (
            'MSG:2003,0,3,"Error \'Scsi error - MEDIUM ERROR:L-EC UNCORRECTABLE ERROR\' occurred while reading"\n' + OPENED
        )
        (text, titles), calls = self.scan((scratched, {0: {}}))
        self.assertEqual(calls, 1)

    def test_a_list_of_titles_from_a_dropped_scan_is_never_ripped_from(self) -> None:
        log_dir = self.root / "logs"
        log_dir.mkdir()
        results = [(DROPPED_OUT, {0: {}, 1: {}, 2: {}})] * rip.DISC_OPEN_ATTEMPTS
        with patch.object(rip, "_read_makemkv_disc_info", side_effect=results), patch.object(
            rip, "_disc_identity", return_value=None
        ):
            with self.assertRaises(rip.RipError) as raised:
                rip._disc_info_for_rip(self.conn, self.cfg, self.job_id, "dev:D:", "D:", log_dir)
        self.assertIn("lost the disc while MakeMKV was scanning", str(raised.exception))
        self.assertTrue((log_dir / "makemkv_disc_info.log").exists())

    def test_scan_gives_up_after_the_last_attempt(self) -> None:
        (text, _), calls = self.scan(*[(COULD_NOT_OPEN, {})] * rip.DISC_OPEN_ATTEMPTS)
        self.assertEqual(calls, rip.DISC_OPEN_ATTEMPTS)
        self.assertTrue(rip._could_not_open_disc(text))

    def test_auto_rescue_gives_up_scanning_the_drive_sooner(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_mode="auto")
        _, calls = self.scan(*[(COULD_NOT_OPEN, {})] * rip.DISC_OPEN_ATTEMPTS)
        self.assertEqual(calls, 2)

    def test_an_image_gets_every_scan_attempt_in_auto_mode(self) -> None:
        self.cfg = dataclasses.replace(self.cfg, rescue_mode="auto")
        with patch.object(
            rip, "_read_makemkv_disc_info", side_effect=[(COULD_NOT_OPEN, {})] * rip.DISC_OPEN_ATTEMPTS
        ) as read:
            rip._scan_disc_with_retries(self.conn, self.cfg, self.job_id, "iso:C:/x/disc.iso", None)
        self.assertEqual(read.call_count, rip.DISC_OPEN_ATTEMPTS)

    def test_an_opened_disc_with_no_titles_is_not_retried(self) -> None:
        _, calls = self.scan(("TCOUNT:0\n", {}))
        self.assertEqual(calls, 1)

    def test_an_unregistered_makemkv_is_not_waited_on(self) -> None:
        (text, _), calls = self.scan((NOT_REGISTERED, {}), (OPENED, {0: {}}))
        self.assertEqual(calls, 1)
        self.assertTrue(rip._needs_registration(text))

    def test_an_unregistered_makemkv_is_not_blamed_on_the_drive(self) -> None:
        message = rip._describe_makemkv_failure(NOT_REGISTERED, Path("makemkv_disc_info.log"))
        self.assertIn("needs registering", message)
        self.assertNotIn("select that drive", message)

    def test_an_unregistered_rip_is_not_retried(self) -> None:
        (_, exit_code), calls = self.rip_attempts((NOT_REGISTERED, 11), ("saved", 0), auto_retries=3, drive_retries=8)
        self.assertEqual((exit_code, calls), (11, 1))

    def rip_attempts(self, *results, leave_file=False, auto_retries=0, drive_retries=2):
        out = self.root / "rip_output"
        out.mkdir(exist_ok=True)

        remaining = list(results)

        def fake_rip(**kwargs):
            if leave_file:
                (out / "title_t00.mkv").write_bytes(b"x")
            return remaining.pop(0)

        with patch.object(rip, "_run_makemkv_rip_streaming", side_effect=fake_rip) as run, patch.object(
            rip, "_wait_for_disc"
        ) as wait:
            outcome = rip._rip_with_retries(
                conn=self.conn,
                job_id=self.job_id,
                output_dir=out,
                auto_retries=auto_retries,
                drive_retries=drive_retries,
                drive_retry_seconds=120.0,
            )
        self.waits = [call.args[4] for call in wait.call_args_list]
        return outcome, run.call_count

    def test_rip_retries_an_open_failure(self) -> None:
        (_, exit_code), calls = self.rip_attempts((COULD_NOT_OPEN, 11), ("saved", 0))
        self.assertEqual((exit_code, calls), (0, 2))

    def test_rip_does_not_retry_other_failures(self) -> None:
        (_, exit_code), calls = self.rip_attempts(("Encountered 11 errors of type 'Read Error'", 1))
        self.assertEqual((exit_code, calls), (1, 1))

    def test_rip_does_not_retry_once_something_was_saved(self) -> None:
        (_, exit_code), calls = self.rip_attempts((COULD_NOT_OPEN, 11), leave_file=True)
        self.assertEqual((exit_code, calls), (11, 1))

    READ_ERRORS = "Encountered 11 errors of type 'Read Error'"
    # Captain America: Civil War, 27 minutes into its second attempt.
    DROPPED_OUT = (
        "MSG:2003,0,3,\"Error 'Scsi error - NOT READY:MEDIUM NOT PRESENT - TRAY OPEN' occurred while "
        "reading '/BDMV/STREAM/00300.m2ts' at offset '15136063488'\"\n"
        'MSG:5037,516,2,"Copy complete. 0 titles saved, 1 failed."\n'
    )

    def test_a_drive_that_lost_the_disc_is_retried_past_the_ordinary_limit(self) -> None:
        # One early dropout used to spend the only retry there was.
        (_, exit_code), calls = self.rip_attempts(
            (self.DROPPED_OUT, rip.MAKEMKV_SAVED_NOTHING),
            (self.DROPPED_OUT, rip.MAKEMKV_SAVED_NOTHING),
            ("saved", 0),
            auto_retries=1,
            drive_retries=8,
        )
        self.assertEqual((exit_code, calls), (0, 3))

    def test_each_drive_retry_waits_longer_up_to_a_ceiling(self) -> None:
        self.rip_attempts(*[(self.DROPPED_OUT, 1)] * 7, drive_retries=6)
        self.assertEqual(self.waits, [120.0, 240.0, 480.0, 960.0, 1800.0, 1800.0])

    def test_drive_retries_are_limited(self) -> None:
        (_, exit_code), calls = self.rip_attempts(*[(self.DROPPED_OUT, 1)] * 3, auto_retries=5, drive_retries=2)
        self.assertEqual((exit_code, calls), (1, 3))

    def test_the_failure_names_the_drive_not_the_disc(self) -> None:
        message = rip._describe_makemkv_failure(self.DROPPED_OUT, Path("makemkv.log"))
        self.assertIn("drive stopped seeing the disc", message)
        self.assertNotIn("damaged", message)

    def wait_for_disc(self, *presences, delay=0.0):
        disc = {"volume_serial": 1, "volume_label": "CIVIL_WAR"}
        with patch.object(rip, "DRIVE_POLL_SECONDS", 0), patch.object(
            rip, "_disc_presence", side_effect=list(presences)
        ) as presence:
            rip._wait_for_disc(self.conn, self.job_id, "D:", disc, delay)
        return presence.call_count

    def test_an_open_tray_is_waited_out(self) -> None:
        self.assertEqual(self.wait_for_disc("absent", "absent", "same"), 3)

    def test_a_different_disc_stops_the_retries(self) -> None:
        with self.assertRaises(rip.RipError) as raised:
            self.wait_for_disc("absent", "different")
        self.assertIn("different disc", str(raised.exception))

    def test_a_disc_that_never_comes_back_is_given_up_on(self) -> None:
        with patch.object(rip, "DRIVE_WAIT_FOR_DISC_SECONDS", 0), self.assertRaises(rip.RipError) as raised:
            self.wait_for_disc("absent", "absent", "absent")
        self.assertIn("has not shown it again", str(raised.exception))

    def test_a_disc_the_drive_never_showed_is_not_waited_on_for_an_hour(self) -> None:
        # Descendants 3: MakeMKV saw an empty drive, so did Windows, and the
        # job waited sixty minutes for a disc to "come back" before saying so.
        class Empty:
            def __init__(self, letter):
                raise rip.rescue.DeviceGone("no media")

        waits = []

        def wait(conn, job_id, drive, disc, delay, **kwargs):
            waits.append(kwargs)
            raise rip.RipError("gave up")

        with patch.object(rip.rescue, "WindowsDiscDevice", Empty), patch.object(rip, "_wait_for_disc", wait):
            with self.assertRaises(rip.RipError):
                rip._open_rescue_device(self.conn, self.job_id, "D:", "D:", None)
            with self.assertRaises(rip.RipError):
                rip._open_rescue_device(self.conn, self.job_id, "D:", "D:", {"volume_serial": 1, "volume_label": "X"})
        self.assertEqual(waits, [{"give_up_seconds": rip.NEVER_SEEN_WAIT_SECONDS, "never_seen": True}, {}])
        self.assertLessEqual(rip.NEVER_SEEN_WAIT_SECONDS, 600)

    def test_a_disc_never_shown_is_reported_as_that(self) -> None:
        with patch.object(rip, "DRIVE_POLL_SECONDS", 0), patch.object(
            rip, "_disc_presence", return_value="absent"
        ), self.assertRaises(rip.RipError) as raised:
            rip._wait_for_disc(self.conn, self.job_id, "D:", None, 0.0, give_up_seconds=0, never_seen=True)
        self.assertIn("is not showing a disc", str(raised.exception))
        self.assertIn("put it back in", str(raised.exception))
        self.assertNotIn("partway through", str(raised.exception))

    def test_the_wait_can_be_cancelled(self) -> None:
        transition_job(self.conn, self.job_id, "error")
        with self.assertRaises(rip.RipError):
            self.wait_for_disc("absent", delay=600.0)

    def test_the_wait_shows_as_a_wait(self) -> None:
        self.wait_for_disc("same")
        row = self.conn.execute("SELECT kind, detail FROM job_progress WHERE job_id = ?", (self.job_id,)).fetchone()
        self.assertEqual(row["kind"], "waiting")

    def presence(self, drives, disc={"volume_serial": 1, "volume_label": "CIVIL_WAR"}):
        with patch.object(rip, "discover_optical_drives", return_value=drives):
            return rip._disc_presence("D:", disc)

    def test_the_disc_is_recognised_by_serial_and_label(self) -> None:
        drive = {"drive": "D:", "has_media": True, "volume_serial": 1, "volume_label": "CIVIL_WAR"}
        self.assertEqual(self.presence([drive]), "same")
        self.assertEqual(self.presence([dict(drive, volume_serial=2, volume_label="WONKA")]), "different")
        self.assertEqual(self.presence([dict(drive, has_media=False)]), "absent")
        # The whole drive dropping off USB is the same fault, not a reason to stop.
        self.assertEqual(self.presence([{"drive": "E:", "has_media": True}]), "absent")

    def test_a_rip_that_failed_partway_is_started_again(self) -> None:
        (_, exit_code), calls = self.rip_attempts((self.READ_ERRORS, 1), ("saved", 0), auto_retries=1)
        self.assertEqual((exit_code, calls), (0, 2))

    def test_the_failed_attempt_is_cleared_before_the_retry(self) -> None:
        (self.root / "rip_output").mkdir()
        (self.root / "rip_output" / "half_t00.mkv").write_bytes(b"x")
        with patch.object(rip, "_run_makemkv_rip_streaming", side_effect=[(self.READ_ERRORS, 1), ("saved", 0)]):
            rip._rip_with_retries(
                conn=self.conn, job_id=self.job_id, output_dir=self.root / "rip_output", auto_retries=1
            )
        self.assertEqual(list((self.root / "rip_output").glob("*.mkv")), [])

    def test_automatic_retries_are_limited(self) -> None:
        (_, exit_code), calls = self.rip_attempts(*[(self.READ_ERRORS, 1)] * 2, auto_retries=1)
        self.assertEqual((exit_code, calls), (1, 2))

    def test_a_stalled_rip_is_not_started_again(self) -> None:
        stalled = f"{rip.STALL_NOTE} 900s (11,904 MB written); MakeMKV was stopped."
        (_, exit_code), calls = self.rip_attempts((stalled, rip.MAKEMKV_STALLED), auto_retries=3)
        self.assertEqual((exit_code, calls), (rip.MAKEMKV_STALLED, 1))

    def test_an_expired_key_is_not_retried(self) -> None:
        (_, _), calls = self.rip_attempts(("This application version is too old.", 1), auto_retries=3)
        self.assertEqual(calls, 1)

    def test_cancelling_during_the_wait_stops_the_retries(self) -> None:
        transition_job(self.conn, self.job_id, "error")
        self.conn.commit()
        with self.assertRaises(rip.RipError):
            self.scan((COULD_NOT_OPEN, {}), (OPENED, {0: {}}))


if __name__ == "__main__":
    unittest.main()
