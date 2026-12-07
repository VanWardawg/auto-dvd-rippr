"""
A whole-disc rip that saved some titles and failed the rest.

Brother Bear on DVD. The drive could not open the disc for the scan, so every
title was ripped without knowing which was the film. Three ten-minute extras
saved; the drive then lost the disc 336 MB into the film and MakeMKV failed it
and everything after it: "3 titles saved, 6 failed", exit code 0. The job
logged "Ripped 3 title(s)" and moved on without the film.
"""

import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rip  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.state import create_job, transition_job  # noqa: E402
from test_single_episode import build_config  # noqa: E402

REAL_STREAMING = rip._run_makemkv_rip_streaming

# Lengths in the order MakeMKV numbers its output: the film is title 3.
ADDED = [("9", "0:09:58"), ("10", "0:08:31"), ("19", "0:09:12"), ("41", "1:24:29"), ("44", "0:02:46"), ("45", "0:04:01")]
LOST_THE_DISC = (
    "MSG:2003,0,3,\"Error 'Scsi error - NOT READY:MEDIUM NOT PRESENT - TRAY OPEN' occurred while reading "
    "'/VIDEO_TS/VTS_23_1.VOB' at offset '335970304'\"\n"
)


def makemkv_run(failed: list[int], added=ADDED, because: str = "") -> str:
    """The robot output of one `mkv ... all` run that failed the given titles."""
    lines = []
    for label, length in added:
        line = f'MSG:3028,16777216,3,"Title #{label} was added (1 cell(s), {length})","Title #%1 was added","{label}"'
        lines += [line, line]  # MakeMKV really does print each of these twice
    lines.append(f'MSG:5014,131072,2,"Saving {len(added)} titles into directory file://out"')
    text = "\n".join(lines) + "\n" + (because if failed else "")
    for index in failed:
        text += f'MSG:5003,0,2,"Failed to save title {index} to file out/X_t{index:02d}.mkv"\n'
    saved = len(added) - len(failed)
    text += f'MSG:5004,128,2,"{saved} titles saved, {len(failed)} failed","%1 titles saved, %2 failed"\n'
    return text


class FailedTitlesThatMatterTests(unittest.TestCase):
    def test_the_film_failing_matters(self) -> None:
        self.assertEqual(
            rip._failed_titles_that_matter(makemkv_run([3, 4, 5])),
            "3 of 6 title(s), among them title 3 (84:29)",
        )

    def test_nothing_failing_is_fine(self) -> None:
        self.assertIsNone(rip._failed_titles_that_matter(makemkv_run([])))

    def test_a_failed_extra_does_not_cost_a_disc_whose_film_ripped(self) -> None:
        self.assertIsNone(rip._failed_titles_that_matter(makemkv_run([4])))

    def test_a_failed_episode_among_episodes_matters(self) -> None:
        episodes = [("1", "0:22:10"), ("2", "0:21:55"), ("3", "0:22:30"), ("4", "0:03:00")]
        self.assertIn("title 1 (21:55)", rip._failed_titles_that_matter(makemkv_run([1], added=episodes)))

    def test_a_failure_of_unknown_length_matters(self) -> None:
        self.assertEqual(rip._failed_titles_that_matter(makemkv_run([2], added=[])[0:0] + (
            'MSG:5003,0,2,"Failed to save title 2 to file out/X_t02.mkv"\n'
            'MSG:5004,128,2,"2 titles saved, 1 failed"\n'
        )), "1 of 3 title(s)")


class PartialSaveRipTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.out = self.root / "rip_output"
        self.logs = self.root / "logs"
        self.out.mkdir()
        self.logs.mkdir()
        self.exe = self.root / "makemkvcon64.exe"
        self.exe.write_text("")
        self.runs = 0

    def fake_makemkv(self, failures: list[list[int]]):
        """Each run fails the next list of titles and saves the rest; exit code 0 every time."""

        def fake_stream(**kwargs):
            failed = failures[self.runs]
            self.runs += 1
            for index in range(len(ADDED)):
                if index not in failed:
                    (self.out / f"X_t{index:02d}.mkv").write_bytes(b"title")
            kwargs["log_file"].write(makemkv_run(failed, because=LOST_THE_DISC))
            return 0

        return fake_stream

    def run_streaming(self, failures):
        with patch.object(rip, "_resolve_makemkv_cli_path", return_value=self.exe), patch.object(
            rip, "_stream_one_makemkv_rip", side_effect=self.fake_makemkv(failures)
        ), patch.object(rip, "_ensure_job_still_ripping"), patch.object(rip, "append_job_log"):
            return REAL_STREAMING(
                conn=unittest.mock.MagicMock(),
                job_id="job",
                makemkv_path=str(self.exe),
                output_dir=self.out,
                log_path=self.logs / "makemkv.log",
                source_spec="dev:D:",
                timeout_seconds=600,
                title_ids=None,
            )

    def test_a_rip_that_failed_the_film_is_a_failed_rip(self) -> None:
        log_text, exit_code = self.run_streaming([[3, 4, 5]])
        self.assertEqual(exit_code, 1)
        self.assertIn(rip.PARTIAL_SAVE_NOTE, log_text)

    def test_a_rip_that_failed_only_an_extra_is_accepted(self) -> None:
        _, exit_code = self.run_streaming([[5]])
        self.assertEqual(exit_code, 0)

    def test_the_rip_is_retried_until_the_film_is_saved(self) -> None:
        failures = [[3, 4, 5], []]

        def streaming(**kwargs):
            return self.run_streaming(failures)

        with patch.object(rip, "_run_makemkv_rip_streaming", side_effect=streaming), patch.object(
            rip, "_wait_for_disc"
        ) as waited, patch.object(rip, "_disc_identity", return_value=None), patch.object(rip, "append_job_log"):
            _, exit_code = rip._rip_with_retries(
                conn=unittest.mock.MagicMock(),
                job_id="job",
                output_dir=self.out,
                drive_retries=8,
                log_path=self.logs / "makemkv.log",
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.runs, 2)
        # The drive dropping out is what failed it, so it waits for the drive.
        waited.assert_called_once()
        self.assertTrue((self.out / "X_t03.mkv").exists())

    def test_the_failure_says_what_was_lost(self) -> None:
        log_text, _ = self.run_streaming([[3]])
        message = rip._describe_makemkv_failure(log_text.replace(LOST_THE_DISC, ""), self.logs / "makemkv.log")
        self.assertIn("title 3 (84:29)", message)
        self.assertIn("saved only part of the disc", message)


class PartialSaveRecoveryTests(unittest.TestCase):
    def test_resume_does_not_adopt_the_titles_a_refused_rip_left(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = build_config(Path(tmp))
            conn = open_db(cfg.db_path)
            try:
                job_id = create_job(conn, disc_label="BROTHER_BEAR", media_type="movie")
                transition_job(conn, job_id, "ripping")
                conn.commit()
                job_root = Path(cfg.staging_root) / "jobs" / job_id
                (job_root / "rip_output").mkdir(parents=True)
                (job_root / "logs").mkdir(parents=True)
                (job_root / "rip_output" / "X_t00.mkv").write_bytes(b"extra")
                (job_root / "logs" / "makemkv.log").write_text(
                    makemkv_run([3]) + f"\n{rip.PARTIAL_SAVE_NOTE} 1 of 6 title(s); treating as a failure.\n",
                    encoding="utf-8",
                )
                with patch.object(rip, "_build_title_metadata") as probed:
                    self.assertIsNone(rip.recover_completed_rip(conn, cfg, job_id))
                probed.assert_not_called()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
