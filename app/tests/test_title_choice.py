"""
Choosing the titles to rip by hand (rip_title_selection = "ask").

An Arrested Development DVD carried a 2:48 "play all" of its eight episodes as
title 1. Its disc scan failed on a struggling drive, automatic selection fell
back to ripping everything, and MakeMKV hung analysing the play-all. "ask"
scans, stops for a person to tick titles, and rips only those -- and never
falls back to ripping everything when the scan has nothing to show.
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
from autorippr.config import ConfigError, load_config  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.state import create_job, get_job, transition_job  # noqa: E402
from test_single_episode import build_config  # noqa: E402


def disc_info_text(titles: list[tuple[int, str, str]]) -> str:
    """(title id, length, source playlist) -> MakeMKV `info` output."""
    lines = []
    for title_id, length, source in titles:
        lines += [
            f'TINFO:{title_id},2,0,"ARRESTED_DEVELOPMENT_S1_D3"',
            f'TINFO:{title_id},9,0,"{length}"',
            f'TINFO:{title_id},10,0,"1.0 GB"',
            f'TINFO:{title_id},16,0,"{source}"',
        ]
    return "\n".join(lines) + "\n"


# Play-all first, then eight ~21 min episodes and two short extras.
DISC = [(0, "2:48:32", "pgc_play_all")] + [
    (n, "0:21:04", f"pgc_{n}") for n in range(1, 9)
] + [(9, "0:04:11", "pgc_extra_a"), (10, "0:07:08", "pgc_extra_b")]


class ManualTitleChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = dataclasses.replace(build_config(self.root), rip_title_selection="ask")
        self.conn = open_db(self.cfg.db_path)
        self.job_id = create_job(self.conn, disc_label="ARRESTED_DEVELOPMENT_S1_D3", media_type="tv")
        transition_job(self.conn, self.job_id, "identifying")
        transition_job(self.conn, self.job_id, "ripping")
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def scan(self, titles) -> dict:
        text = disc_info_text(titles)
        logs = self.root / "jobs" / self.job_id / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "makemkv_disc_info.log").write_text(text, encoding="utf-8")
        return rip._parse_makemkv_info_output(text)

    def plan(self, info: dict):
        with patch.object(rip, "_tmdb_episode_runtime_minutes", return_value=None):
            return rip._plan_title_selection(self.conn, self.cfg, self.job_id, info)

    def describe(self) -> dict:
        return rip.describe_rip_title_choice(self.conn, self.cfg, get_job(self.conn, self.job_id))

    def test_scan_pauses_before_ripping(self) -> None:
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan(DISC))
        self.assertTrue(get_job(self.conn, self.job_id)["awaiting_review"])
        self.assertTrue(self.describe()["pending"])

    def test_episodes_are_ticked_and_play_all_is_flagged(self) -> None:
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan(DISC))
        described = self.describe()
        self.assertEqual(described["suggested_title_ids"], list(range(1, 9)))
        self.assertEqual([t["title_id"] for t in described["titles"] if t["play_all"]], [0])
        self.assertEqual(len(described["titles"]), 11)

    def test_only_the_chosen_titles_are_ripped(self) -> None:
        info = self.scan(DISC)
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(info)
        rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [3, 1, 2])
        self.assertFalse(get_job(self.conn, self.job_id)["awaiting_review"])
        self.assertFalse(self.describe()["pending"])
        self.assertEqual(self.plan(info), ([1, 2, 3], {}))
        # Recovery reads the planned count back from this log line.
        self.assertEqual(rip._expected_title_count_from_logs(self.conn, self.job_id), 3)

    def test_choice_follows_the_playlist_when_titles_renumber(self) -> None:
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan(DISC))
        rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [1])
        renumbered = [(0, "0:21:04", "pgc_1"), (1, "2:48:32", "pgc_play_all")]
        self.assertEqual(self.plan(self.scan(renumbered))[0], [0])

    def test_a_choice_missing_from_a_new_scan_asks_again(self) -> None:
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan(DISC))
        rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [9])
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan([(0, "0:21:04", "pgc_1")]))
        self.assertEqual(self.describe()["chosen_title_ids"], [])

    def test_failed_scan_does_not_rip_everything(self) -> None:
        with self.assertRaises(rip.RipError) as caught:
            self.plan({})
        self.assertIn("Resume", str(caught.exception))

    def test_titles_not_on_the_disc_are_refused(self) -> None:
        self.scan(DISC)
        with self.assertRaises(rip.RipError):
            rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [42])
        with self.assertRaises(rip.RipError):
            rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [])

    def test_leftover_rip_must_be_the_chosen_set(self) -> None:
        self.scan(DISC)
        ripped = [
            rip.RipTitleMetadata(title_id=t, duration_seconds=1264.0, chapter_count=6, source_file="x", raw_metadata={})
            for t in (1, 2)
        ]
        self.assertFalse(rip._recovered_rip_is_the_chosen_set(self.conn, self.cfg, self.job_id, ripped))
        rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [1, 2])
        self.assertTrue(rip._recovered_rip_is_the_chosen_set(self.conn, self.cfg, self.job_id, ripped))
        rip.choose_rip_titles(self.conn, self.cfg, self.job_id, [1, 2, 3])
        self.assertFalse(rip._recovered_rip_is_the_chosen_set(self.conn, self.cfg, self.job_id, ripped))

    def test_single_episode_disc_is_still_scanned(self) -> None:
        with patch.object(rip, "_separate_scan_is_wasted", return_value=True), patch.object(
            rip, "_disc_identity", return_value=None
        ), patch.object(rip, "_reusable_disc_scan", return_value=None), patch.object(
            rip, "_scan_disc_with_retries", return_value=(disc_info_text(DISC), {1: {}})
        ) as scanned:
            rip._disc_info_for_rip(self.conn, self.cfg, self.job_id, "dev:E:", "E:", self.root)
        scanned.assert_called_once()

    def test_movie_version_picker_stays_hidden(self) -> None:
        with self.assertRaises(rip.TitleChoiceNeeded):
            self.plan(self.scan(DISC))
        job = dict(get_job(self.conn, self.job_id), media_type="movie", movie_mode="single")
        described = rip.describe_title_versions(self.conn, self.cfg, job)
        self.assertFalse(bool(described and described["pending"]))

    def test_ask_is_a_valid_setting(self) -> None:
        path = self.root / "config.json"
        path.write_text('{"tmdb_api_key": "k", "rip_title_selection": "ask"}', encoding="utf-8")
        try:
            self.assertEqual(load_config(str(path)).rip_title_selection, "ask")
        except ConfigError as exc:
            if "rip_title_selection" in str(exc):
                raise


if __name__ == "__main__":
    unittest.main()
