"""
A disc whose film is a short, with a longer title beside it.

Mickey's Christmas Carol (26 minutes) on Blu-ray: title 3 is the film, title 0
the same film without a two-second logo, and title 2 a 29-minute reel of four
bonus cartoons. Nothing reaches the 45 minutes that makes a title a cut of a
feature, so the version question never came up and longest-wins would rip the
cartoon reel and name it as the film.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rip, tmdb  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.state import create_job, get_job, transition_job  # noqa: E402
from test_single_episode import build_config  # noqa: E402
from test_title_versions import disc_info_text  # noqa: E402


# The real disc, trimmed to the titles that matter.
MICKEY = [
    (0, "0:25:39", "01800.mpls", "7.5 GB"),
    (1, "0:04:10", "00301.mpls", "1.1 GB"),
    (2, "0:29:07", "00305.mpls(1)", "8.5 GB"),
    (3, "0:25:41", "00800.mpls", "7.6 GB"),
    (5, "0:07:12", "00306.mpls", "2.0 GB"),
]

# Exact sizes, as the disc reports them: title 3 is the larger copy of the film.
SIZES = "".join(
    f'TINFO:{title_id},11,0,"{size}"' + chr(10)
    for title_id, size in ((0, 8085583872), (2, 9142124544), (3, 8089798656))
)


class ShortFilmTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = build_config(Path(self._tmp.name))
        self.conn = open_db(self.cfg.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def plan(self, titles, runtime, movie_mode: str = "single"):
        job_id = create_job(self.conn, disc_label="MICKEYS_CHRISTMAS_CAROL", media_type="movie", movie_mode=movie_mode)
        transition_job(self.conn, job_id, "ripping")
        self.conn.commit()
        info = rip._parse_makemkv_info_output(disc_info_text(titles) + SIZES)
        lookup = patch.object(rip, "lookup_movie_runtime_minutes", return_value=runtime)
        if isinstance(runtime, Exception):
            lookup = patch.object(rip, "lookup_movie_runtime_minutes", side_effect=runtime)
        with lookup:
            selected, alternates = rip._plan_title_selection(self.conn, self.cfg, job_id, info)
        self.assertFalse(get_job(self.conn, job_id)["awaiting_review"])
        return selected, alternates

    def test_the_title_matching_tmdb_is_ripped_not_the_longest(self) -> None:
        selected, alternates = self.plan(MICKEY, 26.0)
        self.assertEqual(selected, [3])
        # The same film without the logo is the fallback if title 3 will not read.
        self.assertEqual(alternates, {3: [0]})

    def test_without_tmdb_the_longest_is_ripped_as_before(self) -> None:
        self.assertEqual(self.plan(MICKEY, None)[0], [2])

    def test_a_failed_lookup_does_not_fail_the_rip(self) -> None:
        self.assertEqual(self.plan(MICKEY, RuntimeError("no network"))[0], [2])

    def test_a_runtime_that_fits_no_title_changes_nothing(self) -> None:
        self.assertEqual(self.plan(MICKEY, 40.0)[0], [2])

    def test_a_runtime_between_two_titles_changes_nothing(self) -> None:
        # 27.4 is 1.7 minutes from each: not a clear match for either.
        self.assertEqual(self.plan(MICKEY, 27.4)[0], [2])

    def test_a_longest_title_that_matches_is_left_to_normal_selection(self) -> None:
        self.assertEqual(self.plan(MICKEY, 29.0)[0], [2])

    def test_the_film_the_job_was_identified_as_supplies_the_runtime(self) -> None:
        # The disc's own name, "... 30th Anniversary Special Edition", finds
        # nothing on TMDB; the lookup made from the label as the rip starts does.
        job_id = create_job(self.conn, disc_label="MICKEYS_CHRISTMAS_CAROL", media_type="movie")
        transition_job(self.conn, job_id, "ripping")
        self.conn.execute(
            "INSERT INTO tmdb_candidates (job_id, tmdb_id, media_type, title, year, score, score_breakdown_json)"
            " VALUES (?, 14813, 'movie', 'Mickey''s Christmas Carol', 1983, 0.76, '{}')",
            (job_id,),
        )
        self.conn.commit()
        info = rip._parse_makemkv_info_output(disc_info_text(MICKEY) + SIZES)
        with patch.object(tmdb, "_cached_tmdb_get", return_value={"runtime": 26}) as detail, patch.object(
            rip, "lookup_movie_runtime_minutes", return_value=None
        ) as search:
            selected, _ = rip._plan_title_selection(self.conn, self.cfg, job_id, info)
        self.assertEqual(selected, [3])
        self.assertEqual(detail.call_args.args[2], "/movie/14813")
        search.assert_not_called()

    def test_the_disc_label_is_searched_when_the_disc_name_finds_nothing(self) -> None:
        job_id = create_job(self.conn, disc_label="MICKEYS_CHRISTMAS_CAROL", media_type="movie")
        transition_job(self.conn, job_id, "ripping")
        self.conn.commit()
        info = rip._parse_makemkv_info_output(disc_info_text(MICKEY) + SIZES)
        with patch.object(rip, "lookup_movie_runtime_minutes", return_value=26.0) as search:
            rip._plan_title_selection(self.conn, self.cfg, job_id, info)
        self.assertIn("MICKEYS_CHRISTMAS_CAROL", search.call_args.args[2])

    def test_double_features_are_unaffected(self) -> None:
        self.assertEqual(sorted(self.plan(MICKEY, 26.0, movie_mode="double_feature")[0]), [2, 3])


if __name__ == "__main__":
    unittest.main()
