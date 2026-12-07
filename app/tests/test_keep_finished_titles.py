"""
A retry keeps the titles that already finished.

ATLANTIS THE LOST EMPIRE, a double feature of 16.7 GB and 23.5 GB, on a drive
that dropped out at random: five attempts stopped 0.3, 3.5, 1.3, 9.4 and
14.8 GB into the first film. MakeMKV cannot resume a title, but every retry
also deleted any title that had finished, so the drive had to read both films
back to back without one dropout.
"""

import json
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

DISC = {"volume_serial": 1234, "volume_label": "ATLANTIS THE LOST EMPIRE"}
OTHER_DISC = {"volume_serial": 99, "volume_label": "ALADDIN"}
REAL_STREAMING = rip._run_makemkv_rip_streaming
LOST_THE_DISC = "Scsi error - NOT READY:MEDIUM NOT PRESENT - TRAY OPEN"


class KeepFinishedTitlesTests(unittest.TestCase):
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
        self.calls: list[str] = []

    def stream(self, outcomes: dict[str, list[int]]):
        """A fake MakeMKV: per title, the exit code of each successive run."""

        def fake_stream(**kwargs):
            selector = kwargs["cmd"][-2]
            self.calls.append(selector)
            code = outcomes[selector].pop(0)
            path = self.out / f"Atlantis_t{int(selector):02d}.mkv"
            # A dropout leaves a truncated file; a clean run leaves a whole one.
            path.write_bytes(b"whole film" if code == 0 else b"part")
            return code

        return fake_stream

    def run_streaming(self, outcomes, title_ids=(15, 18)):
        with patch.object(rip, "_resolve_makemkv_cli_path", return_value=self.exe), patch.object(
            rip, "_stream_one_makemkv_rip", side_effect=self.stream(outcomes)
        ), patch.object(rip, "_ensure_job_still_ripping"), patch.object(rip, "append_job_log"):
            _, exit_code = REAL_STREAMING(
                conn=unittest.mock.MagicMock(),
                job_id="job",
                makemkv_path=str(self.exe),
                output_dir=self.out,
                log_path=self.logs / "makemkv.log",
                source_spec="dev:D:",
                timeout_seconds=600,
                title_ids=list(title_ids),
            )
        return exit_code

    def run_with_retries(self, outcomes):
        """The whole retry loop, as execute_rip_job drives it."""

        def streaming(**kwargs):
            code = self.run_streaming(outcomes)
            return (LOST_THE_DISC if code else "saved"), code

        with patch.object(rip, "_run_makemkv_rip_streaming", side_effect=streaming), patch.object(
            rip, "_wait_for_disc"
        ), patch.object(rip, "_disc_identity", return_value=DISC), patch.object(rip, "append_job_log"):
            return rip._rip_with_retries(
                conn=unittest.mock.MagicMock(),
                job_id="job",
                output_dir=self.out,
                drive_retries=8,
                log_path=self.logs / "makemkv.log",
            )

    def films(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(self.out.glob("*.mkv"))}

    def test_a_dropout_in_the_second_film_does_not_redo_the_first(self) -> None:
        _, exit_code = self.run_with_retries({"15": [0], "18": [1, 0]})
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.calls, ["15", "18", "18"])
        self.assertEqual(
            self.films(), {"Atlantis_t15.mkv": b"whole film", "Atlantis_t18.mkv": b"whole film"}
        )

    def test_the_interrupted_film_is_still_started_over(self) -> None:
        _, exit_code = self.run_with_retries({"15": [1, 1, 0], "18": [0]})
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.calls, ["15", "15", "15", "18"])

    def test_pressing_retry_keeps_a_finished_film_from_the_same_disc(self) -> None:
        self.assertNotEqual(self.run_streaming({"15": [0], "18": [1]}), 0)
        kept = rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        # No disc identity was on record for that first run, so nothing carries over...
        self.assertEqual(kept, set())

        # ...but a run that opened the ledger for this disc does carry over.
        rip._clear_stale_rip_output(self.out)
        self.assertNotEqual(self.run_streaming({"15": [0], "18": [1]}), 0)
        kept = rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.assertEqual(kept, {"Atlantis_t15.mkv"})
        self.assertEqual(rip._clear_stale_rip_output(self.out, keep=kept), 1)

        self.calls.clear()
        self.assertEqual(self.run_streaming({"18": [0]}), 0)
        self.assertEqual(self.calls, ["18"])

    def test_a_different_disc_keeps_nothing(self) -> None:
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        self.assertEqual(rip._begin_finished_titles(self.logs, self.out, OTHER_DISC, 120), set())

    def test_a_different_minlength_keeps_nothing(self) -> None:
        # Title numbers are only comparable under the same --minlength.
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        self.assertEqual(rip._begin_finished_titles(self.logs, self.out, DISC, 600), set())

    def test_an_unidentifiable_disc_keeps_nothing(self) -> None:
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        self.assertEqual(rip._begin_finished_titles(self.logs, self.out, None, 120), set())

    def test_a_finished_file_that_changed_size_is_ripped_again(self) -> None:
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        (self.out / "Atlantis_t15.mkv").write_bytes(b"cut")
        self.assertEqual(rip._finished_title_files(self.logs, self.out), {})

    def test_a_finished_title_no_longer_selected_is_removed(self) -> None:
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        rip._clear_stale_rip_output(self.out, keep={"Atlantis_t15.mkv"})
        self.calls.clear()
        self.assertEqual(self.run_streaming({"18": [0]}, title_ids=(18,)), 0)
        self.assertEqual(sorted(self.films()), ["Atlantis_t18.mkv"])

    def test_a_failed_title_is_never_on_the_ledger(self) -> None:
        self.run_streaming({"15": [1]})
        record = json.loads((self.logs / rip.FINISHED_TITLES_RECORD).read_text(encoding="utf-8")) if (
            self.logs / rip.FINISHED_TITLES_RECORD
        ).exists() else {"titles": {}}
        self.assertEqual(record["titles"], {})

    def test_a_scan_that_cannot_open_the_disc_still_counts_as_a_drive_failure(self) -> None:
        # With a finished film on disk, "could not open" must not be mistaken
        # for a rip that got somewhere.
        rip._begin_finished_titles(self.logs, self.out, DISC, 120)
        self.run_streaming({"15": [0], "18": [1]})
        (self.out / "Atlantis_t18.mkv").unlink()
        results = [('MSG:5010,0,0,"Failed to open disc","Failed to open disc"', 1), ("saved", 0)]
        with patch.object(rip, "_run_makemkv_rip_streaming", side_effect=results), patch.object(
            rip, "_wait_for_disc"
        ) as wait, patch.object(rip, "_disc_identity", return_value=DISC), patch.object(rip, "append_job_log"):
            _, exit_code = rip._rip_with_retries(
                conn=unittest.mock.MagicMock(),
                job_id="job",
                output_dir=self.out,
                drive_retries=2,
                log_path=self.logs / "makemkv.log",
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(wait.call_count, 1)


if __name__ == "__main__":
    unittest.main()
