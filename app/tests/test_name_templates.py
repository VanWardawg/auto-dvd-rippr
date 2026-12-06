"""
Naming templates let each person lay out their library their own way.

The defaults must reproduce, byte for byte, the names every earlier version
wrote: a library already on the NAS would otherwise get a second copy of every
show under a slightly different name. A template is checked when the config
loads, so a typo is reported in Settings and not by a job failing hours later.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr.config import ConfigError, load_config  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.name_templates import (  # noqa: E402
    DEFAULT_MOVIE_TEMPLATE,
    DEFAULT_TV_TEMPLATE,
    TemplateError,
    render_template,
    validate_template,
)
from autorippr.naming import _finalize_tv, _tv_relative_path, movie_relative_path  # noqa: E402
from autorippr.state import create_job  # noqa: E402


def cfg(**templates):
    return SimpleNamespace(
        collision_policy="skip",
        movie_name_template=templates.get("movie", DEFAULT_MOVIE_TEMPLATE),
        tv_name_template=templates.get("tv", DEFAULT_TV_TEMPLATE),
    )


class DefaultLayoutTests(unittest.TestCase):
    def test_films_keep_a_folder_each(self) -> None:
        self.assertEqual(
            movie_relative_path(cfg(), "Home Alone", 1990),
            Path("Home Alone (1990)") / "Home Alone (1990).mkv",
        )

    def test_a_film_without_a_year_is_named_without_brackets(self) -> None:
        self.assertEqual(movie_relative_path(cfg(), "Home Alone", None), Path("Home Alone") / "Home Alone.mkv")

    def test_episodes_keep_the_plex_layout(self) -> None:
        self.assertEqual(
            _tv_relative_path(cfg(), "The Good Life (1975)", "The Good Life", 1975, 3, [5], "The Wind-Break War"),
            Path("The Good Life (1975)") / "Season 03" / "The Good Life (1975) - s03e05 - The Wind-Break War.mkv",
        )

    def test_a_two_episode_file_names_both(self) -> None:
        self.assertEqual(
            _tv_relative_path(cfg(), "Show (2006)", "Show", 2006, 1, [1, 2], "One & Two").name,
            "Show (2006) - s01e01-e02 - One & Two.mkv",
        )

    def test_a_title_ending_in_dots_keeps_them(self) -> None:
        # with_suffix would have read "...." as an extension and cut it off.
        self.assertEqual(
            _tv_relative_path(cfg(), "The Good Life (1975)", "The Good Life", 1975, 1, [2], "Say Little Hen ....").name,
            "The Good Life (1975) - s01e02 - Say Little Hen .....mkv",
        )


class CustomLayoutTests(unittest.TestCase):
    def test_films_can_sit_loose_in_the_films_folder(self) -> None:
        self.assertEqual(
            movie_relative_path(cfg(movie="{title_year}"), "Home Alone", 1990),
            Path("Home Alone (1990).mkv"),
        )

    def test_any_episode_format_can_be_written(self) -> None:
        template = "{show}/S{season}/{show}_{season:02}_{episode:02}"
        self.assertEqual(
            _tv_relative_path(cfg(tv=template), "The Good Life (1975)", "The Good Life", 1975, 3, [5], "x"),
            Path("The Good Life") / "S3" / "The Good Life_03_05.mkv",
        )

    def test_backslashes_separate_folders_too(self) -> None:
        self.assertEqual(
            render_template("{title}\\{year}\\{title}", {"title": "Film", "year": 1990}),
            Path("Film") / "1990" / "Film",
        )

    def test_a_folder_level_that_comes_out_empty_is_dropped(self) -> None:
        self.assertEqual(
            render_template("{year}/{title}", {"title": "Film", "year": None}),
            Path("Film"),
        )

    def test_a_custom_template_is_used_by_the_real_finalize(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        conn = open_db(str(root / "a.db"))
        self.addCleanup(conn.close)
        job_id = create_job(conn, disc_label="GOOD_LIFE", media_type="tv")
        mkv = root / "t00.mkv"
        mkv.write_text("data")
        rip_id = conn.execute(
            "INSERT INTO rip_titles (job_id, title_id, duration_seconds, source_file) VALUES (?,?,?,?)",
            (job_id, 0, 1500.0, str(mkv)),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO episode_mappings (
                job_id, rip_title_id, season_number, episode_start, episode_end,
                tmdb_episode_ids_json, episode_titles_json, confidence, reason,
                manual_override, needs_split
            ) VALUES (?,?,?,?,?,?,?,?,?,0,0)
            """,
            (job_id, rip_id, 3, 5, 5, "[]", json.dumps(["The Wind-Break War"]), 0.9, "test"),
        )
        conn.commit()
        out = root / "out"
        items = _finalize_tv(
            conn, cfg(tv="{show}/{season:02}/{show} {episode_code}"), job_id, out,
            "The Good Life (1975)", 3, show="The Good Life", year=1975,
        )
        self.assertEqual(
            Path(items[0]["local_path"]).relative_to(out),
            Path("The Good Life") / "03" / "The Good Life s03e05.mkv",
        )
        self.assertTrue(Path(items[0]["local_path"]).exists())


class ValidationTests(unittest.TestCase):
    def test_blank_means_the_default(self) -> None:
        self.assertEqual(validate_template("  ", "movie"), DEFAULT_MOVIE_TEMPLATE)
        self.assertEqual(validate_template(None, "tv"), DEFAULT_TV_TEMPLATE)

    def test_the_defaults_are_valid(self) -> None:
        self.assertEqual(validate_template(DEFAULT_MOVIE_TEMPLATE, "movie"), DEFAULT_MOVIE_TEMPLATE)
        self.assertEqual(validate_template(DEFAULT_TV_TEMPLATE, "tv"), DEFAULT_TV_TEMPLATE)

    def test_rejected_templates(self) -> None:
        cases = {
            "unknown token": ("{show}/{episode_name}", "tv"),
            "film token in a TV template": ("{title_year}/{episode}", "tv"),
            "no episode number, so every episode would share a name": ("{show}/{episode_title}", "tv"),
            "no title": ("{year}", "movie"),
            "a character Windows forbids": ("{title}: {year}", "movie"),
            "climbing out of the folder": ("../{title}", "movie"),
            "an absolute path": ("/{title}", "movie"),
            "an unmatched brace": ("{title", "movie"),
            "a number format on text": ("{title:d}", "movie"),
            "a conversion": ("{title!r}", "movie"),
        }
        for reason, (template, kind) in cases.items():
            with self.subTest(reason), self.assertRaises(TemplateError):
                validate_template(template, kind)

    def test_a_bad_template_stops_the_config_loading_with_a_clear_message(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.json"
        path.write_text(json.dumps({
            "tmdb_api_key": "k", "makemkv_path": "m", "ffmpeg_path": "f", "ffprobe_path": "p",
            "staging_root": "s", "nas_root": "n", "tv_name_template": "{show}/{episode_name}",
        }), encoding="utf-8")
        with self.assertRaises(ConfigError) as ctx:
            load_config(str(path))
        self.assertIn("{episode_name}", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
