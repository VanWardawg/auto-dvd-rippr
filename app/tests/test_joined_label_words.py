"""
A disc label with its words run together.

A disc labelled "HocusPocus" was searched for as one word. TMDB answered with
Hocuspocus (1966), a German film, which scored over the threshold on its own
title; Hocus Pocus (1993) was never among the candidates, so neither the
length of the feature nor the year of the disc could speak for it, and the
file went to the NAS under the wrong film.
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import tmdb  # noqa: E402
from test_film_identification import _DbCase, film  # noqa: E402


class JoinedWordsTests(_DbCase):
    def searched(self, label: str) -> list[str]:
        job_id = self.movie(label)
        seen: list[str] = []

        def rank(**kwargs):
            seen.extend(variant["query"] for variant in kwargs["query_variants"])
            return [film(10439, "Hocus Pocus", 1993, 0.5, query="hocus pocus")]

        with patch.object(tmdb, "_rank_candidates_for_query_variants", side_effect=rank), patch.object(
            tmdb, "_collect_movie_title_hints", return_value=[]
        ):
            tmdb.identify_job_with_tmdb(self.conn, self.cfg, job_id, before_rip=True)
        return seen

    def test_words_run_together_are_also_searched_apart(self) -> None:
        self.assertEqual(self.searched("HocusPocus"), ["hocuspocus", "hocus pocus"])

    def test_the_label_as_written_is_still_searched_first(self) -> None:
        # McFarland splits wrongly, which is why the split is only ever extra.
        self.assertEqual(self.searched("McFarland")[0], "mcfarland")

    def test_a_label_with_its_words_already_apart_is_searched_once(self) -> None:
        self.assertEqual(self.searched("HOCUS_POCUS"), ["hocus pocus"])
        self.assertEqual(self.searched("Hocus_Pocus"), ["hocus pocus"])


if __name__ == "__main__":
    unittest.main()
