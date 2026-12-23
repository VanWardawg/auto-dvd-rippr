"""
Moving a film on the NAS after it was filed under the wrong title.

A Jungle Book disc was filed as Jungle Book (1942) and corrected to The Jungle
Book (1967). The move was refused: the job's TMDB candidates included The
Jungle Book (2016), which was on the NAS from another disc, so two files
"matched". The job's own record of where its file went was among them and was
not trusted over a guess. Had that record been missing, the other disc's film
would have been the only match, and would have been moved and renamed.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr.db import open_db  # noqa: E402
from autorippr.job_ops import remap_job_remote_output  # noqa: E402
from autorippr.state import create_job  # noqa: E402


class RemapRemoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.nas = root / "nas"
        self.conn = open_db(str(root / "t.db"))
        self.cfg = SimpleNamespace(nas_root=str(self.nas))
        self.job_id = create_job(self.conn, disc_label="JUNGLE_BOOK", media_type="movie", optical_drive="D:")
        self.mine = self.film("Jungle Book", 1942, b"mine")
        self.other = self.film("The Jungle Book", 2016, b"another disc")
        for tmdb_id, title, year, score in (
            (23033, "Jungle Book", 1942, 0.72),
            (9325, "The Jungle Book", 1967, 0.68),
            (278927, "The Jungle Book", 2016, 0.59),
        ):
            self.conn.execute(
                "INSERT INTO tmdb_candidates (job_id, tmdb_id, media_type, title, year, score) VALUES (?, ?, 'movie', ?, ?, ?)",
                (self.job_id, tmdb_id, title, year, score),
            )
        self.conn.execute(
            "INSERT INTO job_selected_media (job_id, media_type, tmdb_id, title, year, created_at, updated_at) "
            "VALUES (?, 'movie', 9325, 'The Jungle Book', 1967, 'now', 'now')",
            (self.job_id,),
        )
        self.conn.execute(
            "INSERT INTO outputs (job_id, local_path, nas_path, transfer_status) VALUES (?, 'gone', ?, 'done')",
            (self.job_id, str(self.mine)),
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def film(self, title: str, year: int, content: bytes) -> Path:
        path = self.nas / "Movies" / f"{title} ({year})" / f"{title} ({year}).mkv"
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        return path

    def test_the_jobs_own_file_is_moved_and_another_discs_is_left_alone(self) -> None:
        result = remap_job_remote_output(self.conn, self.cfg, self.job_id)
        self.assertEqual(result["status"], "moved")
        moved = self.nas / "Movies" / "The Jungle Book (1967)" / "The Jungle Book (1967).mkv"
        self.assertEqual(moved.read_bytes(), b"mine")
        self.assertFalse(self.mine.exists())
        self.assertEqual(self.other.read_bytes(), b"another disc")


if __name__ == "__main__":
    unittest.main()
