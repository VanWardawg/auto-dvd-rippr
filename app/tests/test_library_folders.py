"""
TV shows and films can each be sent to their own folder.

Before, the NAS copy always wrote under <nas_root>\\TVShows and
<nas_root>\\Movies. Those stay the defaults, so an existing config keeps
writing exactly where it did. A folder name is taken under nas_root; a full
path is used as it is, which lets the two libraries live on different shares.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr.config import AppConfig, ConfigError, library_root, load_config  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.state import create_job  # noqa: E402
from autorippr.transfer import transfer_job_outputs  # noqa: E402

PAYLOAD = b"library folder payload " * 2000

BASE_CONFIG = {
    "tmdb_api_key": "test-key",
    "makemkv_path": r"C:\mk.exe",
    "ffmpeg_path": r"C:\ffmpeg.exe",
    "ffprobe_path": r"C:\ffprobe.exe",
    "staging_root": r"C:\staging",
    "nas_root": r"Z:\media",
}


class LoadConfigTests(unittest.TestCase):
    def _load(self, **extra):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.json"
        path.write_text(json.dumps({**BASE_CONFIG, **extra}), encoding="utf-8")
        return load_config(str(path))

    def test_an_existing_config_keeps_the_old_layout(self) -> None:
        cfg = self._load()
        self.assertEqual(library_root(cfg, "tv"), Path(r"Z:\media") / "TVShows")
        self.assertEqual(library_root(cfg, "movie"), Path(r"Z:\media") / "Movies")

    def test_a_blank_setting_means_the_default(self) -> None:
        cfg = self._load(nas_tv_folder="  ", nas_movies_folder="")
        self.assertEqual(cfg.nas_tv_folder, "TVShows")
        self.assertEqual(cfg.nas_movies_folder, "Movies")

    def test_a_folder_name_goes_under_the_nas_root(self) -> None:
        cfg = self._load(nas_tv_folder="TV Shows\\", nas_movies_folder="Films")
        self.assertEqual(library_root(cfg, "tv"), Path(r"Z:\media") / "TV Shows")
        self.assertEqual(library_root(cfg, "movie"), Path(r"Z:\media") / "Films")

    def test_a_full_path_is_used_as_it_is(self) -> None:
        cfg = self._load(nas_tv_folder=r"Y:\Television", nas_movies_folder=r"\\nas2\films")
        self.assertEqual(library_root(cfg, "tv"), Path(r"Y:\Television"))
        self.assertEqual(library_root(cfg, "movie"), Path(r"\\nas2\films"))

    def test_a_relative_folder_may_not_climb_out_of_the_nas_root(self) -> None:
        with self.assertRaises(ConfigError):
            self._load(nas_movies_folder=r"..\elsewhere")


class TransferDestinationTests(unittest.TestCase):
    def _transfer(self, media_type: str, **folders) -> tuple[Path, dict]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "nas").mkdir()
        values = dict(
            tmdb_api_key="test-key",
            makemkv_path=r"C:\mk.exe",
            ffmpeg_path=r"C:\ffmpeg.exe",
            ffprobe_path=r"C:\ffprobe.exe",
            staging_root=str(root),
            nas_root=str(root / "nas"),
            db_path=str(root / "autorippr.db"),
            log_path=str(root / "autorippr.log"),
        )
        values.update({k: (v.format(root=root) if isinstance(v, str) else v) for k, v in folders.items()})
        cfg = AppConfig(**values)
        conn = open_db(cfg.db_path)
        self.addCleanup(conn.close)

        job_id = create_job(conn, disc_label="DISC", media_type=media_type)
        relative = (
            Path("Film (1990)") / "Film (1990).mkv"
            if media_type == "movie"
            else Path("Show (2006)") / "Season 01" / "Show (2006) - s01e01 - Pilot.mkv"
        )
        local = root / "jobs" / job_id / "finalized" / relative
        local.parent.mkdir(parents=True)
        local.write_bytes(PAYLOAD)
        conn.execute(
            "INSERT INTO outputs (job_id, local_path, transfer_status) VALUES (?,?,?)",
            (job_id, str(local), "pending"),
        )
        conn.commit()
        result = transfer_job_outputs(conn, cfg, job_id)
        nas_path = conn.execute("SELECT nas_path FROM outputs WHERE job_id = ?", (job_id,)).fetchone()[0]
        return root, {"result": result, "nas_path": Path(nas_path), "relative": relative}

    def test_tv_defaults_to_tvshows_under_the_nas_root(self) -> None:
        root, out = self._transfer("tv")
        self.assertEqual(out["nas_path"], root / "nas" / "TVShows" / out["relative"])
        self.assertEqual(out["nas_path"].read_bytes(), PAYLOAD)

    def test_tv_goes_to_a_renamed_folder(self) -> None:
        root, out = self._transfer("tv", nas_tv_folder="TV")
        self.assertEqual(out["nas_path"], root / "nas" / "TV" / out["relative"])
        self.assertTrue(out["nas_path"].exists())
        self.assertFalse((root / "nas" / "TVShows").exists())

    def test_films_go_to_a_full_path_outside_the_nas_root(self) -> None:
        root, out = self._transfer("movie", nas_movies_folder="{root}/elsewhere/Films")
        self.assertEqual(out["nas_path"], root / "elsewhere" / "Films" / out["relative"])
        self.assertEqual(out["nas_path"].read_bytes(), PAYLOAD)
        self.assertFalse((root / "nas" / "Movies").exists())


if __name__ == "__main__":
    unittest.main()
