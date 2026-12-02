"""
A DVD that carries the film twice: widescreen, and reframed to 4:3.

A Bug's Life has the full-screen film as title 0 (4.1 GB) and the widescreen
one as title 1 (3.5 GB), two seconds apart. They are the same cut, so nobody is
asked to choose, and the larger copy won: the library got the full-screen film.
"""

import sys
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from autorippr import rip  # noqa: E402
from autorippr.makemkv import build_title_candidates, feature_versions, select_titles  # noqa: E402


def scan(titles) -> str:
    """(title id, length, bytes, aspect or None) -> MakeMKV `info` output."""
    lines = []
    for title_id, length, size, aspect in titles:
        lines += [
            f'TINFO:{title_id},9,0,"{length}"',
            f'TINFO:{title_id},11,0,"{size}"',
            f'TINFO:{title_id},27,0,"B_t{title_id:02d}.mkv"',
            f'SINFO:{title_id},0,1,6201,"Video"',
            f'SINFO:{title_id},0,19,0,"720x480"',
        ]
        if aspect:
            lines.append(f'SINFO:{title_id},0,20,0,"{aspect}"')
        lines += [f'SINFO:{title_id},1,1,6202,"Audio"', f'SINFO:{title_id},1,3,0,"eng"']
    return "\n".join(lines) + "\n"


# The real disc's two feature titles, plus a short extra.
A_BUGS_LIFE = [
    (0, "1:34:32", 4458037248, "4:3"),
    (1, "1:34:30", 3772018688, "16:9"),
    (2, "0:05:10", 200000000, "4:3"),
]


def candidates(titles):
    return build_title_candidates(rip._parse_makemkv_info_output(scan(titles)))


class WidescreenPreferenceTests(unittest.TestCase):
    def select(self, titles):
        return select_titles(candidates(titles), media_type="movie")

    def test_the_scan_records_each_titles_shape(self) -> None:
        self.assertEqual([c.aspect_ratio for c in candidates(A_BUGS_LIFE)], ["4:3", "16:9", "4:3"])

    def test_the_widescreen_copy_is_ripped(self) -> None:
        selection = self.select(A_BUGS_LIFE)
        self.assertEqual(selection.title_ids, [1])
        self.assertIn("widescreen", selection.reason)

    def test_the_full_screen_copy_stays_as_the_fallback(self) -> None:
        # If the widescreen copy sits on unreadable sectors, its twin is tried.
        self.assertEqual(self.select(A_BUGS_LIFE).alternates, {1: [0]})

    def test_they_are_still_one_version_not_two(self) -> None:
        self.assertEqual([v.title_id for v in feature_versions(candidates(A_BUGS_LIFE))], [1])

    def test_two_copies_of_the_same_shape_still_go_by_size(self) -> None:
        both_wide = [(0, "1:34:32", 4458037248, "16:9"), (1, "1:34:30", 3772018688, "16:9"), A_BUGS_LIFE[2]]
        selection = self.select(both_wide)
        self.assertEqual(selection.title_ids, [0])
        self.assertNotIn("widescreen", selection.reason)

    def test_a_scan_without_shapes_still_goes_by_size(self) -> None:
        unknown = [(t, length, size, None) for t, length, size, _ in A_BUGS_LIFE]
        self.assertEqual(self.select(unknown).title_ids, [0])

    def test_a_full_screen_only_film_is_still_ripped(self) -> None:
        self.assertEqual(self.select([A_BUGS_LIFE[0], A_BUGS_LIFE[2]]).title_ids, [0])


if __name__ == "__main__":
    unittest.main()
