"""
Telling which film a disc is before the rip is over.

A disc labelled "DESCENDANTS" was made in June 2015 and its feature runs 112
minutes: plainly Disney's Descendants. The job said "TMDB candidates need
manual review" all the same, because the lookup made as the rip started had
the label and nothing else -- the length was known thirty seconds later and
went unused until the whole disc had been ripped, and the date the disc was
made was never looked at.

The safety half matters more than the accuracy half, as it does for runtime.
The year a disc was made can rule a film out -- nothing is on a disc older
than itself -- and can do no more: studios press the original again the year
its sequel or remake comes out, so the year must never favour a film.
"""

import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

import main as cli  # noqa: E402
from autorippr import pipeline, rip, tmdb  # noqa: E402
from autorippr.db import SCHEMA_VERSION, open_db  # noqa: E402
from autorippr.state import create_job, list_job_logs, transition_job  # noqa: E402
from autorippr.tmdb import TmdbError, UNSURE_BEFORE_RIP_PREFIX, _score_disc_year  # noqa: E402
from test_single_episode import build_config  # noqa: E402

WEIGHTS = {
    "title_similarity": 0.52,
    "year_proximity": 0.18,
    "runtime_fit": 0.12,
    "season_hint": 0.10,
    "popularity": 0.05,
    "votes": 0.03,
}


def film(tmdb_id, title, year, score, *, delta=None, query="descendants"):
    """A scored candidate as the ranking returns it; ``delta`` is minutes off the disc's length."""
    breakdown = {
        "weights": dict(WEIGHTS),
        "title_similarity": 1.0,
        "year_proximity": 0.5,
        "runtime_fit": 0.5,
        "query": query,
        "hint_year": None,
    }
    if delta is not None:
        breakdown["runtime_delta_minutes"] = delta
        breakdown["runtime_lookup"] = "resolved"
    return {
        "tmdb_id": tmdb_id,
        "media_type": "movie",
        "title": title,
        "year": year,
        "score": score,
        "score_breakdown": breakdown,
        "selected": 0,
        "manual_override": 0,
    }


def descendants(*, with_length: bool):
    """The real scores of 2026-12-05; the length adds or takes 0.06."""
    return [
        film(277217, "Descendants", 2015, 0.801 if with_length else 0.741, delta=0.0 if with_length else None),
        film(60831, "Descendants", 2008, 0.661 if with_length else 0.721, delta=98.0 if with_length else None),
        film(417320, "Descendants 2", 2017, 0.753 if with_length else 0.693, delta=1.0 if with_length else None),
    ]


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = build_config(self.root)
        self.conn = open_db(self.cfg.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def movie(self, label: str = "DESCENDANTS", *, disc_year: int | None = None, **kwargs) -> str:
        job_id = create_job(self.conn, disc_label=label, media_type="movie", optical_drive="D:", **kwargs)
        transition_job(self.conn, job_id, "ripping")
        if disc_year is not None:
            self.conn.execute("UPDATE jobs SET disc_year = ? WHERE id = ?", (disc_year, job_id))
        self.conn.commit()
        return job_id

    def messages(self, job_id: str) -> list[str]:
        return [str(row["message"]) for row in list_job_logs(self.conn, job_id)]

    def identify(self, job_id: str, ranked, **kwargs) -> dict:
        with patch.object(tmdb, "_rank_candidates_for_query_variants", return_value=ranked), patch.object(
            tmdb, "_build_identify_queries", return_value=[{"query": "x", "source": "disc_label"}]
        ):
            return tmdb.identify_job_with_tmdb(self.conn, self.cfg, job_id, **kwargs)

    def chosen(self, job_id: str) -> int | None:
        row = self.conn.execute("SELECT tmdb_id FROM job_selected_media WHERE job_id = ?", (job_id,)).fetchone()
        return int(row["tmdb_id"]) if row else None


class DiscYearScoreTests(unittest.TestCase):
    def test_a_film_newer_than_its_disc_is_ruled_out(self) -> None:
        self.assertEqual(_score_disc_year(2015, 2017), 0.0)
        self.assertEqual(_score_disc_year(2015, 2024), 0.0)

    def test_a_film_from_the_year_of_the_disc_is_not_favoured(self) -> None:
        # A 2017 pressing of Descendants is not Descendants 2 for being made
        # the year that came out.
        self.assertEqual(_score_disc_year(2017, 2017), 0.5)
        self.assertEqual(_score_disc_year(2017, 2015), 0.5)
        self.assertEqual(_score_disc_year(2013, 2003), 0.5)

    def test_a_december_disc_for_a_january_film_is_not_a_contradiction(self) -> None:
        self.assertEqual(_score_disc_year(2015, 2016), 0.5)

    def test_a_film_with_no_date_is_left_alone(self) -> None:
        self.assertEqual(_score_disc_year(2015, None), 0.5)


class DiscYearReadingTests(unittest.TestCase):
    def disc(self, name: str, when: datetime) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / name
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        os.utime(path, (when.timestamp(), when.timestamp()))
        return tmp.name

    def test_a_dvd_is_dated_by_its_video_manager(self) -> None:
        self.assertEqual(rip.disc_authored_year(self.disc("VIDEO_TS/VIDEO_TS.IFO", datetime(2015, 6, 29))), 2015)

    def test_a_blu_ray_is_dated_by_its_index(self) -> None:
        self.assertEqual(rip.disc_authored_year(self.disc("BDMV/index.bdmv", datetime(2019, 3, 2))), 2019)

    def test_a_date_from_before_dvds_existed_is_not_a_date(self) -> None:
        self.assertIsNone(rip.disc_authored_year(self.disc("VIDEO_TS/VIDEO_TS.IFO", datetime(1980, 1, 1))))

    def test_a_date_in_the_future_is_not_a_date(self) -> None:
        later = datetime(date.today().year + 2, 1, 1)
        self.assertIsNone(rip.disc_authored_year(self.disc("VIDEO_TS/VIDEO_TS.IFO", later)))

    def test_no_disc_is_no_year(self) -> None:
        self.assertIsNone(rip.disc_authored_year(None))
        self.assertIsNone(rip.disc_authored_year(self.disc("OTHER/file", datetime(2015, 1, 1))))


class IdentifyTests(_DbCase):
    def test_the_label_alone_is_not_enough_and_says_so_plainly(self) -> None:
        job_id = self.movie()
        result = self.identify(job_id, descendants(with_length=False), before_rip=True)
        self.assertTrue(result["needs_review"])
        said = [m for m in self.messages(job_id) if m.startswith(UNSURE_BEFORE_RIP_PREFIX)]
        self.assertEqual(len(said), 1)
        self.assertIn("Descendants (2015)", said[0])
        self.assertIn("the disc label alone", said[0])
        self.assertFalse(any("manual review" in m for m in self.messages(job_id)))

    def test_it_is_said_once_however_often_it_looks(self) -> None:
        job_id = self.movie()
        for _ in range(3):
            self.identify(job_id, descendants(with_length=False), before_rip=True)
        self.assertEqual(sum(m.startswith(UNSURE_BEFORE_RIP_PREFIX) for m in self.messages(job_id)), 1)

    def test_after_the_rip_being_unsure_is_still_a_stop(self) -> None:
        job_id = self.movie()
        self.identify(job_id, descendants(with_length=False))
        self.assertIn("TMDB candidates need manual review", self.messages(job_id))

    def test_the_scanned_length_settles_it(self) -> None:
        job_id = self.movie()
        result = self.identify(job_id, descendants(with_length=True), runtime_minutes=112.0, before_rip=True)
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.chosen(job_id), 277217)
        self.assertAlmostEqual(result["avg_runtime_minutes"], 112.0)

    def test_the_disc_year_rules_out_the_sequel_that_came_later(self) -> None:
        job_id = self.movie(disc_year=2015)
        result = self.identify(job_id, descendants(with_length=True), runtime_minutes=112.0, before_rip=True)
        by_id = {c["tmdb_id"]: c for c in result["top_candidates"]}
        self.assertAlmostEqual(by_id[277217]["score"], 0.801, places=3)
        self.assertAlmostEqual(by_id[417320]["score"], 0.663, places=3)
        self.assertAlmostEqual(by_id[60831]["score"], 0.661, places=3)
        self.assertEqual(self.chosen(job_id), 277217)

    def test_a_later_pressing_is_not_taken_for_the_sequel_of_that_year(self) -> None:
        # What the replay of past discs caught: both run 112 minutes or so.
        job_id = self.movie(disc_year=2017)
        result = self.identify(job_id, descendants(with_length=True), runtime_minutes=112.0, before_rip=True)
        self.assertEqual(result["top_candidates"][0]["tmdb_id"], 277217)
        self.assertEqual(self.chosen(job_id), 277217)

    def sequel_leads(self, *, with_length: bool):
        # A label the search matches to the sequel first.
        return [
            film(417320, "Descendants 2", 2017, 0.78, delta=1.0 if with_length else None),
            film(277217, "Descendants", 2015, 0.76, delta=0.0 if with_length else None),
        ]

    def test_ruling_the_leader_out_does_not_choose_on_its_own(self) -> None:
        # The disc is older than the sequel, so the sequel goes. What is left
        # clears the threshold, but only the disc's date says it is right.
        job_id = self.movie(disc_year=2015)
        result = self.identify(job_id, self.sequel_leads(with_length=False), before_rip=True)
        self.assertEqual(result["top_candidates"][0]["tmdb_id"], 277217)
        self.assertTrue(result["needs_review"])
        self.assertIsNone(self.chosen(job_id))

    def test_ruling_the_leader_out_chooses_when_the_length_agrees(self) -> None:
        job_id = self.movie(disc_year=2015)
        result = self.identify(job_id, self.sequel_leads(with_length=True), runtime_minutes=112.0, before_rip=True)
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.chosen(job_id), 277217)

    def test_a_year_on_the_label_outranks_the_disc(self) -> None:
        job_id = self.movie("DESCENDANTS 2008", disc_year=2015)
        result = self.identify(job_id, descendants(with_length=False), before_rip=True)
        self.assertIsNone(result["disc_year"])
        self.assertTrue(all("disc_year" not in c["score_breakdown"] for c in result["top_candidates"]))

    def test_a_reissue_is_not_taken_for_the_remake_of_that_year(self) -> None:
        # Disney's 1973 film, pressed again in 2010 as the Ridley Scott film
        # came out. The year must leave the order alone.
        job_id = self.movie("ROBIN_HOOD", disc_year=2010)
        ranked = [
            film(11886, "Robin Hood", 1973, 0.82, delta=0.0, query="robin hood"),
            film(20662, "Robin Hood", 2010, 0.80, delta=57.0, query="robin hood"),
        ]
        result = self.identify(job_id, ranked, runtime_minutes=83.0, before_rip=True)
        self.assertEqual(self.chosen(job_id), 11886)
        self.assertFalse(result["needs_review"])

    def peter_pan(self, *, with_length: bool):
        # The real scores: the 1953 film leads on popularity alone.
        return [
            film(10693, "Peter Pan", 1953, 0.71 if with_length else 0.77, delta=36.0 if with_length else None, query="peter pan"),
            film(10601, "Peter Pan", 2003, 0.82 if with_length else 0.76, delta=0.0 if with_length else None, query="peter pan"),
        ]

    def test_a_shared_title_is_not_settled_by_the_label_alone(self) -> None:
        job_id = self.movie("PETER_PAN")
        result = self.identify(job_id, self.peter_pan(with_length=False), before_rip=True)
        self.assertTrue(result["needs_review"])
        self.assertIsNone(self.chosen(job_id))

    def test_the_length_tells_films_of_one_title_apart(self) -> None:
        job_id = self.movie("PETER_PAN")
        ranked = sorted(self.peter_pan(with_length=True), key=lambda c: -c["score"])
        result = self.identify(job_id, ranked, runtime_minutes=113.0, before_rip=True)
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.chosen(job_id), 10601)

    def test_a_pick_that_never_needed_the_year_is_not_held_up(self) -> None:
        job_id = self.movie("CARS_3", disc_year=2017)
        result = self.identify(job_id, [film(260514, "Cars 3", 2017, 0.84, query="cars 3")], before_rip=True)
        self.assertFalse(result["needs_review"])
        self.assertEqual(self.chosen(job_id), 260514)

    def test_a_guard_that_asks_is_not_overruled(self) -> None:
        # "Asking rather than guessing" was logged and the film then picked
        # anyway, by the heuristic meant for scores just under the threshold.
        job_id = self.movie("ALVIN_AND_THE_CHIPMUNKS_3")
        ranked = [
            film(6477, "Alvin and the Chipmunks", 2007, 0.786, query="alvin and the chipmunks 3"),
            film(23398, "Alvin and the Chipmunks: The Squeakquel", 2009, 0.60, query="alvin and the chipmunks 3"),
            film(50321, "Alvin and the Chipmunks: Chipwrecked", 2011, 0.59, query="alvin and the chipmunks 3"),
        ]
        result = self.identify(job_id, ranked)
        self.assertTrue(any("asking rather than guessing" in m for m in self.messages(job_id)))
        self.assertTrue(result["needs_review"])
        self.assertIsNone(self.chosen(job_id))


# One feature and the usual extras, as MakeMKV's scan reports them.
def scan(*lengths: str) -> dict[int, dict]:
    return {index: {"fields": {"9": length}} for index, length in enumerate(lengths)}


class AfterScanTests(_DbCase):
    def unsure_job(self, **kwargs) -> str:
        job_id = self.movie(**kwargs)
        self.conn.execute(
            "INSERT INTO tmdb_candidates (job_id, tmdb_id, media_type, title, score) VALUES (?, 277217, 'movie', 'Descendants', 0.74)",
            (job_id,),
        )
        self.conn.commit()
        return job_id

    def confirm(self, job_id: str, outcome, disc=None, selection=(0,)):
        effect = {"side_effect": outcome} if isinstance(outcome, BaseException) else {"return_value": outcome}
        with patch.object(rip, "identify_job_with_tmdb", **effect) as ident, patch.object(
            rip, "send_notification"
        ) as send:
            rip.confirm_film_after_scan(
                self.conn,
                self.cfg,
                job_id,
                scan("1:52:00", "0:04:10") if disc is None else disc,
                list(selection) if selection is not None else None,
            )
        return ident, send

    def test_it_looks_again_with_the_length_of_the_feature(self) -> None:
        job_id = self.unsure_job()
        ident, send = self.confirm(job_id, {"needs_review": False})
        self.assertEqual(ident.call_count, 1)
        self.assertAlmostEqual(ident.call_args.kwargs["runtime_minutes"], 112.0)
        self.assertTrue(ident.call_args.kwargs["before_rip"])
        self.assertEqual(send.call_count, 0)

    def test_someone_is_called_only_when_the_length_does_not_settle_it(self) -> None:
        job_id = self.unsure_job()
        _, send = self.confirm(job_id, {"needs_review": True})
        self.assertEqual(send.call_count, 1)
        self.assertTrue(any(m.startswith(rip.FILM_CHOICE_OFFERED) and "112 min" in m for m in self.messages(job_id)))

    def test_a_resumed_rip_does_not_call_twice(self) -> None:
        job_id = self.unsure_job()
        self.confirm(job_id, {"needs_review": True})
        ident, send = self.confirm(job_id, {"needs_review": True})
        self.assertEqual((ident.call_count, send.call_count), (0, 0))

    def test_a_film_already_chosen_is_left_alone(self) -> None:
        job_id = self.unsure_job()
        tmdb._upsert_selected_media(self.conn, job_id, "movie", 277217, "Descendants", 2015, None, None)
        self.conn.commit()
        ident, send = self.confirm(job_id, {"needs_review": True})
        self.assertEqual((ident.call_count, send.call_count), (0, 0))

    def test_several_titles_give_no_length_to_go_on(self) -> None:
        job_id = self.unsure_job()
        ident, send = self.confirm(job_id, {"needs_review": False}, selection=(0, 1))
        self.assertEqual((ident.call_count, send.call_count), (0, 1))
        ident, send = self.confirm(self.unsure_job(), {"needs_review": False}, selection=None)
        self.assertEqual((ident.call_count, send.call_count), (0, 1))

    def test_no_first_lookup_means_no_second(self) -> None:
        # TMDB was unreachable as the job started; the identify stage asks.
        ident, send = self.confirm(self.movie(), {"needs_review": True})
        self.assertEqual((ident.call_count, send.call_count), (0, 0))

    def test_tv_and_multi_movie_discs_are_left_alone(self) -> None:
        tv = create_job(self.conn, disc_label="SHOW_S1_D1", media_type="tv")
        pack = self.unsure_job(movie_mode="double_feature")
        for job_id in (tv, pack):
            ident, send = self.confirm(job_id, {"needs_review": True})
            self.assertEqual((ident.call_count, send.call_count), (0, 0))

    def test_tmdb_going_down_still_asks(self) -> None:
        _, send = self.confirm(self.unsure_job(), TmdbError("TMDB request failed: timed out"))
        self.assertEqual(send.call_count, 1)

    def test_nothing_here_can_fail_the_rip(self) -> None:
        job_id = self.unsure_job()
        with self.assertLogs("autorippr.rip", level="ERROR"):
            self.confirm(job_id, RuntimeError("exploded"))
        with patch.object(rip, "identify_job_with_tmdb", return_value={"needs_review": True}), patch.object(
            rip, "send_notification", side_effect=RuntimeError("notifier exploded")
        ), self.assertLogs("autorippr.rip", level="ERROR"):
            rip.confirm_film_after_scan(self.conn, self.cfg, self.unsure_job(), scan("1:52:00"), [0])


class StartOfJobTests(_DbCase):
    def start(self, job_id: str, *, year=2015, outcome=None):
        with patch.object(pipeline, "disc_authored_year", return_value=year) as dated, patch.object(
            pipeline, "identify_job_with_tmdb", return_value=outcome or {"needs_review": True}
        ) as ident, patch.object(pipeline, "send_notification") as send:
            pipeline._identify_movie_early(self.conn, self.cfg, job_id)
        return dated, ident, send

    def disc_year(self, job_id: str):
        return self.conn.execute("SELECT disc_year FROM jobs WHERE id = ?", (job_id,)).fetchone()["disc_year"]

    def test_the_year_the_disc_was_made_is_kept_with_the_job(self) -> None:
        job_id = self.movie()
        dated, ident, _ = self.start(job_id)
        dated.assert_called_once_with("D:")
        self.assertEqual(self.disc_year(job_id), 2015)
        self.assertTrue(ident.call_args.kwargs["before_rip"])

    def test_a_disc_with_no_usable_date_is_no_obstacle(self) -> None:
        job_id = self.movie()
        _, ident, _ = self.start(job_id, year=None)
        self.assertIsNone(self.disc_year(job_id))
        self.assertEqual(ident.call_count, 1)

    def test_a_drive_that_cannot_be_read_does_not_stop_the_lookup(self) -> None:
        job_id = self.movie()
        with patch.object(pipeline, "disc_authored_year", side_effect=RuntimeError("drive gone")), patch.object(
            pipeline, "identify_job_with_tmdb", return_value={"needs_review": True}
        ) as ident, self.assertLogs("autorippr.pipeline", level="ERROR"):
            pipeline._identify_movie_early(self.conn, self.cfg, job_id)
        self.assertEqual(ident.call_count, 1)

    def test_nobody_is_called_over_before_the_length_is_known(self) -> None:
        _, _, send = self.start(self.movie())
        self.assertEqual(send.call_count, 0)

    def test_an_old_database_gains_the_column(self) -> None:
        # As the installed app's database is: made by the release before this.
        self.conn.execute("ALTER TABLE jobs DROP COLUMN disc_year")
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        self.conn.commit()
        self.conn.close()
        self.conn = open_db(self.cfg.db_path)
        self.assertIn("disc_year", {row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")})


class OfferTests(_DbCase):
    def review(self, message: str) -> dict:
        (self.root / "jobs" / "j" / "logs").mkdir(parents=True, exist_ok=True)
        return cli._build_review_state(
            cfg=SimpleNamespace(staging_root=str(self.root)),
            job={"id": "j", "status": "ripping", "media_type": "movie", "movie_mode": "single"},
            logs=[{"message": message, "timestamp": None}],
            progress_row=None,
            selected_media=None,
            selected_movies=[],
            tmdb_rows=[],
            mapping_rows=[],
            rip_title_rows=[],
            bundle_association=None,
            tmdb_threshold=0.75,
        )["tmdb"]

    def test_the_choice_is_still_offered_while_it_rips(self) -> None:
        state = self.review(UNSURE_BEFORE_RIP_PREFIX + " from the disc label alone.")
        self.assertTrue(state["early"])
        self.assertIn("checked again", state["reason"])

    def test_an_unrelated_line_offers_nothing(self) -> None:
        self.assertFalse(self.review("Starting MakeMKV disc-info scan for D:.")["early"])


if __name__ == "__main__":
    unittest.main()
