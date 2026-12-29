"""
A rip from an image that still has holes in it.

Brother Bear 2 was imaged to 99.97%, and the 1.4 MB that would not read was in
the film. MakeMKV worked around three stretches of it and the job finished
"done" like any other, with nothing on the finished job to say the film has
glitches in it. The image -- an hour's reading -- was deleted as finished
with, so doing better meant imaging the whole disc again.

Now the finished job says what is missing and roughly where, the image is
kept, and the same disc coming back carries on from it and replaces the file
on the NAS if more of it comes out.
"""

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
TESTS_ROOT = Path(__file__).resolve().parent
if str(TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(TESTS_ROOT))

from autorippr import pipeline, rescue, rip  # noqa: E402
from autorippr.db import open_db  # noqa: E402
from autorippr.job_ops import (  # noqa: E402
    clear_job_local_artifacts,
    local_artifact_bytes,
    purge_local_files,
    summarize_reclaimable,
)
from autorippr.rip import RipTitleMetadata  # noqa: E402
from autorippr.state import create_job, transition_job  # noqa: E402
from autorippr.transfer import transfer_job_outputs  # noqa: E402
from test_rescue import dvd_image  # noqa: E402
from test_single_episode import build_config  # noqa: E402

SECTOR = rescue.SECTOR_BYTES


def corrupt(offset: str, flags: int = 16777216) -> str:
    text = f"The source file '/VIDEO_TS/VTS_01_1.VOB' is corrupt or invalid at offset {offset}, attempting to work around"
    template = "The source file '%1' is corrupt or invalid at offset %2, attempting to work around"
    return f'MSG:4004,{flags},2,"{text}","{template}","/VIDEO_TS/VTS_01_1.VOB","{offset}"\n'


# What MakeMKV wrote while ripping Brother Bear 2 from its image: each stretch
# reported several times over, as a range and then sector by sector.
BROTHER_BEAR_2_LOG = (
    'MSG:5014,131072,2,"Saving 1 titles into directory file://C:\\\\x","Saving %1 titles into directory %2","1","x"\n'
    + corrupt("1706534912-1706663936") * 5
    + corrupt("1706534912-1706663936", flags=0) * 2
    + corrupt("1706700800") * 2
    + corrupt("1706702848") * 2
    + corrupt("1747560448-1747689472") * 5
    + corrupt("1747699712") * 2
    + corrupt("1747701760") * 2
    + corrupt("1756866560-1756995584") * 4
    + corrupt("1757091840")
    + 'MSG:5036,260,1,"Copy complete. 1 titles saved.","Copy complete. %1 titles saved.","1"\n'
)

# The film's title set: four 1 GB VOBs and a remainder, as (path, start, sectors).
FILM_FILES = [
    ("VIDEO_TS/VIDEO_TS.IFO", 706, 9),
    ("VIDEO_TS/VTS_01_0.VOB", 7981, 45694),
    ("VIDEO_TS/VTS_01_1.VOB", 53675, 524287),
    ("VIDEO_TS/VTS_01_2.VOB", 577962, 524287),
    ("VIDEO_TS/VTS_01_3.VOB", 1102249, 524287),
    ("VIDEO_TS/VTS_01_4.VOB", 1626536, 524287),
    ("VIDEO_TS/VTS_01_5.VOB", 2150823, 100000),
    ("VIDEO_TS/VTS_02_1.VOB", 2250823, 200000),
]
FILM_BYTES = (4 * 524287 + 100000) * SECTOR
FILM_SECONDS = 4396.0
# The file Brother Bear 2 actually became.
MKV_BYTES = 4_134_119_624


class CorruptSpotTests(unittest.TestCase):
    def test_repeated_reports_become_one_spot_each(self) -> None:
        spots = rescue.corrupt_spots(BROTHER_BEAR_2_LOG)
        self.assertEqual([name for name, _, _ in spots], ["VIDEO_TS/VTS_01_1.VOB"] * 3)
        self.assertEqual([start for _, start, _ in spots], [1706534912, 1747560448, 1756866560])
        self.assertEqual(spots[0][2], 1706702848 + SECTOR)

    def test_a_clean_rip_has_none(self) -> None:
        self.assertEqual(rescue.corrupt_spots('MSG:5036,260,1,"Copy complete. 1 titles saved."\n'), [])
        self.assertEqual(rescue.corrupt_spots(""), [])

    def test_a_spot_is_placed_in_the_film_by_its_share_of_the_bytes(self) -> None:
        spot = rescue.corrupt_spots(BROTHER_BEAR_2_LOG)[0]
        seconds = rescue.spot_seconds(spot, FILM_FILES, FILM_SECONDS, MKV_BYTES)
        # ffprobe finds the picture skipping at 1786 s in the real file.
        self.assertAlmostEqual(seconds, 1786, delta=15)

    def test_all_three_real_gaps_land_within_a_quarter_minute(self) -> None:
        spots = rescue.corrupt_spots(BROTHER_BEAR_2_LOG)
        for spot, actual in zip(spots, (1786.1, 1828.9, 1838.1)):
            seconds = rescue.spot_seconds(spot, FILM_FILES, FILM_SECONDS, MKV_BYTES)
            self.assertAlmostEqual(seconds, actual, delta=15)

    def test_a_gap_is_measured_in_playing_time(self) -> None:
        # The real file is missing 0.22, 0.22 and 0.17 s of picture.
        spots = rescue.corrupt_spots(BROTHER_BEAR_2_LOG)
        lengths = [rescue.lost_seconds(end - start, FILM_SECONDS, MKV_BYTES) for _, start, end in spots]
        for length in lengths:
            self.assertGreater(length, 0.1)
            self.assertLess(length, 0.3)
        # Sixty megabytes of the same film is a minute, not a blink.
        self.assertAlmostEqual(rescue.lost_seconds(60 * 940_000, FILM_SECONDS, MKV_BYTES), 60, delta=3)
        self.assertIsNone(rescue.lost_seconds(1000, None, MKV_BYTES))
        self.assertIsNone(rescue.lost_seconds(1000, FILM_SECONDS, 0))

    def test_a_later_vob_counts_the_ones_before_it(self) -> None:
        spot = ("VIDEO_TS/VTS_01_3.VOB", 1000 * SECTOR, 1064 * SECTOR)
        seconds = rescue.spot_seconds(spot, FILM_FILES, FILM_SECONDS, FILM_BYTES)
        expected = (2 * 524287 + 1000) * SECTOR / (FILM_BYTES * rescue.VOB_OVERHEAD) * FILM_SECONDS
        self.assertAlmostEqual(seconds, expected, delta=1)

    def test_no_time_is_given_when_the_title_is_not_most_of_the_title_set(self) -> None:
        # An episode out of a set of five: bytes into the set say nothing
        # about minutes into the episode.
        spot = rescue.corrupt_spots(BROTHER_BEAR_2_LOG)[0]
        self.assertIsNone(rescue.spot_seconds(spot, FILM_FILES, 1300.0, FILM_BYTES // 5))
        self.assertIsNone(rescue.spot_seconds(spot, FILM_FILES, None, FILM_BYTES))
        self.assertIsNone(rescue.spot_seconds(("BDMV/STREAM/00001.M2TS", 5, 9), FILM_FILES, 100.0, FILM_BYTES))


class KeepBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg = dataclasses.replace(build_config(self.root), rescue_mode="auto", nas_root=str(self.root / "nas"))
        self.conn = open_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        self.job_id = self.new_job()

    def new_job(self, status: str = "ripping") -> str:
        job_id = create_job(self.conn, disc_label="BROTHER_BEAR_2", media_type="movie", optical_drive="D:")
        if status == "ripping":
            transition_job(self.conn, job_id, "ripping")
        self.conn.commit()
        for folder in ("rip_output", "logs", "rescue"):
            (self.root / "jobs" / job_id / folder).mkdir(parents=True)
        return job_id

    def folder(self, job_id: str, name: str) -> Path:
        return self.root / "jobs" / job_id / name

    def job_log(self, job_id: str | None = None) -> str:
        rows = self.conn.execute(
            "SELECT message FROM job_logs WHERE job_id = ? ORDER BY rowid", (job_id or self.job_id,)
        )
        return "\n".join(str(r["message"]) for r in rows)

    def imaged(self, job_id: str, *, missing: int = 704, serial: int = 1173636475) -> Path:
        """An image of a 40-sector-plus disc with `missing` sectors unread, as a finished imaging leaves it."""
        rescue_dir = self.folder(job_id, "rescue")
        image = dvd_image(
            rescue_dir / "disc.iso",
            [(b"VTS_01_1.VOB;1", 30, 6 * SECTOR), (b"VTS_01_2.VOB;1", 36, 4 * SECTOR)],
        )
        total = 10_000
        rescue_map = rescue.RescueMap(total)
        rescue_map.mark(0, total, rescue.GOOD)
        if missing:
            rescue_map.mark(5000, missing, rescue.BAD)
        rescue.save_state(
            rescue_dir / "disc.map.json",
            rescue_map,
            {"volume_serial": serial, "volume_label": "BROTHER_BEAR_2", "total_sectors": total},
            {"dropouts": 3},
        )
        return image

    def ripped(self, job_id: str, log_text: str, size: int = 9 * SECTOR):
        """The state `_rip_disc` leaves after ripping one title from the image."""
        (self.folder(job_id, "rescue") / rip.RESCUE_RIPPED_FLAG).write_text("")
        mkv = self.folder(job_id, "rip_output") / "title_t00.mkv"
        mkv.write_bytes(b"\0" * size)
        titles = [RipTitleMetadata(0, FILM_SECONDS, 20, str(mkv), {})]
        rip._settle_rescue_image(
            self.conn, self.cfg, job_id, self.root / "jobs" / job_id, self.folder(job_id, "logs"), log_text, titles
        )


class SettleImageTests(KeepBase):
    def test_a_clean_rip_deletes_the_image_and_keeps_the_map(self) -> None:
        image = self.imaged(self.job_id, missing=0)
        self.ripped(self.job_id, "MSG:5036,260,1\n")
        self.assertFalse(image.exists())
        self.assertTrue((image.parent / "disc.map.json").is_file())
        self.assertFalse((image.parent / rescue.KEEP_MARKER).exists())
        self.assertNotIn("gap", self.job_log())

    def test_unread_sectors_outside_what_was_ripped_do_not_keep_the_image(self) -> None:
        # Brother Bear: the band that would not read was in an extra.
        image = self.imaged(self.job_id, missing=704)
        self.ripped(self.job_id, "MSG:5036,260,1\n")
        self.assertFalse(image.exists())

    def test_gaps_in_the_film_keep_the_image_and_say_so(self) -> None:
        image = self.imaged(self.job_id)
        self.ripped(self.job_id, BROTHER_BEAR_2_LOG)
        self.assertTrue(image.is_file())
        self.assertTrue((image.parent / rescue.KEEP_MARKER).is_file())
        logged = self.job_log()
        self.assertIn("The film has 3 gap(s)", logged)
        self.assertIn("The disc image is kept", logged)
        record = json.loads((self.folder(self.job_id, "logs") / rescue.GAPS_RECORD).read_text())
        self.assertEqual(len(record["spots"]), 3)

    def test_the_gaps_are_placed_in_the_film_when_that_can_be_told(self) -> None:
        image = self.imaged(self.job_id)
        with patch.object(rip.rescue, "image_files", return_value=FILM_FILES), patch.object(
            rip.Path, "stat", autospec=True, side_effect=self.film_sized(Path.stat)
        ):
            self.ripped(self.job_id, BROTHER_BEAR_2_LOG)
        self.assertTrue(image.is_file())
        logged = self.job_log()
        self.assertIn("roughly 29 and 30 min in", logged)
        self.assertIn("each is well under a second of playing time (the longest about 0.2 s)", logged)

    def test_a_long_gap_is_not_called_brief(self) -> None:
        self.assertIn("about 45 seconds of playing time is missing", rip._gap_lengths_text([45.2]))
        text = rip._gap_lengths_text([0.2, 75.0, 130.0])
        self.assertIn("the longest is about 2.2 minutes", text)
        self.assertIn("about 3.4 minutes is missing in all", text)
        self.assertNotIn("brief", text)
        self.assertIn("could not be worked out", rip._gap_lengths_text([0.2, None]))

    def film_sized(self, real_stat):
        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if path.name == "title_t00.mkv":
                fields = list(result)
                fields[6] = MKV_BYTES
                return type(result)(fields)
            return result

        return stat

    def test_an_image_the_rip_did_not_use_is_left_alone(self) -> None:
        # No flag: this run ripped from the drive, and whatever is in the
        # rescue folder is an earlier attempt's business.
        image = self.imaged(self.job_id)
        mkv = self.folder(self.job_id, "rip_output") / "title_t00.mkv"
        mkv.write_bytes(b"x")
        rip._settle_rescue_image(
            self.conn,
            self.cfg,
            self.job_id,
            self.root / "jobs" / self.job_id,
            self.folder(self.job_id, "logs"),
            BROTHER_BEAR_2_LOG,
            [RipTitleMetadata(0, 60.0, 1, str(mkv), {})],
        )
        self.assertTrue(image.is_file())
        self.assertFalse((image.parent / rescue.KEEP_MARKER).exists())

    def test_a_filled_in_image_is_let_go(self) -> None:
        image = self.imaged(self.job_id)
        self.ripped(self.job_id, BROTHER_BEAR_2_LOG)
        self.ripped(self.job_id, "MSG:5036,260,1\n")
        self.assertFalse(image.exists())
        self.assertFalse((image.parent / rescue.KEEP_MARKER).exists())
        self.assertFalse((self.folder(self.job_id, "logs") / rescue.GAPS_RECORD).exists())


class ReclaimTests(KeepBase):
    def kept(self) -> Path:
        image = self.imaged(self.job_id)
        self.ripped(self.job_id, BROTHER_BEAR_2_LOG)
        self.conn.execute("UPDATE jobs SET status = 'done' WHERE id = ?", (self.job_id,))
        self.conn.commit()
        return image

    def test_the_automatic_clean_up_spares_a_kept_image(self) -> None:
        image = self.kept()
        result = purge_local_files(str(self.root), self.job_id)
        self.assertTrue(image.is_file())
        self.assertFalse(self.folder(self.job_id, "rip_output").exists())
        self.assertGreater(result["freed_bytes"], 0)

    def test_an_image_not_kept_on_purpose_still_goes(self) -> None:
        image = self.imaged(self.job_id)
        purge_local_files(str(self.root), self.job_id)
        self.assertFalse(image.exists())

    def test_a_kept_image_is_not_offered_as_reclaimable_but_is_counted_as_the_jobs(self) -> None:
        image = self.kept()
        purge_local_files(str(self.root), self.job_id)
        self.assertEqual(summarize_reclaimable(self.conn, str(self.root))["total_bytes"], 0)
        self.assertGreaterEqual(local_artifact_bytes(str(self.root), self.job_id), image.stat().st_size)

    def test_clearing_the_job_by_hand_frees_it(self) -> None:
        image = self.kept()
        clear_job_local_artifacts(self.conn, str(self.root), self.job_id)
        self.assertFalse(image.exists())


class AdoptTests(KeepBase):
    DISC = {"volume_serial": 1173636475, "volume_label": "BROTHER_BEAR_2"}

    def setUp(self) -> None:
        super().setUp()
        self.first = self.job_id
        self.imaged(self.first)
        self.ripped(self.first, BROTHER_BEAR_2_LOG)
        self.second = self.new_job()

    def adopt(self, disc=DISC, mode: str = "auto"):
        """Run _rip_disc for the second job; returns what it tried, in order."""
        cfg = dataclasses.replace(self.cfg, rescue_mode=mode)
        calls: list[str] = []

        def rip_from_source(conn, cfg, job_id, source_spec, *args, **kwargs):
            calls.append(source_spec)
            return ("log", {0: {}})

        def make_image(conn, cfg, job_id, drive, rescue_dir, **kwargs):
            calls.append("make-image")
            return rescue_dir / "disc.iso", None

        root = self.root / "jobs" / self.second
        with patch.object(rip, "_disc_identity", return_value=disc), patch.object(
            rip, "_rip_from_source", side_effect=rip_from_source
        ), patch.object(rip, "_make_rescue_image", side_effect=make_image), patch.object(
            rip, "_disc_kind_on_drive", return_value=None
        ):
            rip._rip_disc(
                self.conn, cfg, self.second, "D:", 0, root, root / "rip_output", root / "logs", root / "logs" / "m.log"
            )
        return calls

    def test_the_same_disc_coming_back_carries_on_from_the_kept_image(self) -> None:
        calls = self.adopt()
        self.assertEqual(calls[0], "make-image")
        self.assertTrue((self.folder(self.second, "rescue") / "disc.iso").is_file())
        self.assertTrue((self.folder(self.second, "rescue") / "disc.map.json").is_file())
        self.assertFalse((self.folder(self.first, "rescue") / "disc.iso").exists())
        self.assertFalse((self.folder(self.first, "rescue") / rescue.KEEP_MARKER).exists())
        record = json.loads((self.folder(self.second, "logs") / rescue.REPLACES_RECORD).read_text())
        self.assertEqual(record, {"job_id": self.first, "good_sectors": 10_000 - 704})
        self.assertIn("only the 1.4 MB still missing is read", self.job_log(self.second))

    def test_a_different_disc_leaves_it_alone(self) -> None:
        for disc in (
            {"volume_serial": 42, "volume_label": "BROTHER_BEAR_2"},
            {"volume_serial": 1173636475, "volume_label": "SOMETHING_ELSE"},
            None,
        ):
            with self.subTest(disc=disc):
                calls = self.adopt(disc=disc)
                self.assertEqual(calls, ["dev:D:"])
                self.assertTrue((self.folder(self.first, "rescue") / "disc.iso").is_file())

    def test_rescue_switched_off_leaves_it_alone(self) -> None:
        self.assertEqual(self.adopt(mode="off"), ["dev:D:"])
        self.assertTrue((self.folder(self.first, "rescue") / "disc.iso").is_file())


class ReplaceOnNasTests(KeepBase):
    """The second job's file meets the first job's file on the NAS."""

    def setUp(self) -> None:
        super().setUp()
        self.first = self.job_id
        self.second = self.new_job()
        self.nas_file = self.root / "nas" / "Movies" / "Brother Bear 2 (2006)" / "Brother Bear 2 (2006).mkv"
        self.nas_file.parent.mkdir(parents=True)
        self.nas_file.write_bytes(b"the rip with three gaps in it")
        self.conn.execute(
            "INSERT INTO outputs (job_id, local_path, nas_path, transfer_status) VALUES (?,?,?,?)",
            (self.first, "", str(self.nas_file), "done"),
        )
        local = self.folder(self.second, "finalized") / "Brother Bear 2 (2006)" / "Brother Bear 2 (2006).mkv"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"the rip with the gaps filled in")
        self.conn.execute(
            "INSERT INTO outputs (job_id, local_path, transfer_status) VALUES (?,?,?)",
            (self.second, str(local), "pending"),
        )
        self.conn.commit()

    def took_over(self, *, good_before: int, missing_now: int, from_job: str | None = None) -> None:
        self.imaged(self.second, missing=missing_now)
        (self.folder(self.second, "logs") / rescue.REPLACES_RECORD).write_text(
            json.dumps({"job_id": from_job or self.first, "good_sectors": good_before})
        )

    def status(self) -> str:
        row = self.conn.execute("SELECT transfer_status FROM outputs WHERE job_id = ?", (self.second,)).fetchone()
        return str(row["transfer_status"])

    def test_more_of_the_disc_read_replaces_the_earlier_copy(self) -> None:
        self.took_over(good_before=10_000 - 704, missing_now=0)
        result = transfer_job_outputs(self.conn, self.cfg, self.second)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.nas_file.read_bytes(), b"the rip with the gaps filled in")
        self.assertIn("replacing the earlier copy", self.job_log(self.second))

    def test_nothing_more_read_leaves_the_earlier_copy_and_does_not_fail(self) -> None:
        self.took_over(good_before=10_000 - 704, missing_now=704)
        result = transfer_job_outputs(self.conn, self.cfg, self.second)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.nas_file.read_bytes(), b"the rip with three gaps in it")
        self.assertEqual(self.status(), "done")
        self.assertIn("left as it is", self.job_log(self.second))

    def test_any_other_existing_file_is_still_refused(self) -> None:
        # No image taken over: a name collision is somebody's decision.
        result = transfer_job_outputs(self.conn, self.cfg, self.second)
        self.assertIn("destination_exists", result["errors"][0]["error"])
        self.assertEqual(self.nas_file.read_bytes(), b"the rip with three gaps in it")

    def test_a_file_the_earlier_job_did_not_put_there_is_still_refused(self) -> None:
        other = self.new_job()
        self.took_over(good_before=10_000 - 704, missing_now=0, from_job=other)
        result = transfer_job_outputs(self.conn, self.cfg, self.second)
        self.assertIn("destination_exists", result["errors"][0]["error"])
        self.assertEqual(self.nas_file.read_bytes(), b"the rip with three gaps in it")


class FinishedWithGapsTests(KeepBase):
    def finish(self) -> list[tuple]:
        sent: list[tuple] = []
        self.conn.execute("UPDATE jobs SET status = 'done' WHERE id = ?", (self.job_id,))
        self.conn.commit()
        with patch.object(pipeline, "send_notification", side_effect=lambda *a, **k: sent.append(a)):
            pipeline._notify_outcome(self.conn, self.cfg, self.job_id, {"status": "copying"}, {"status": "done"})
        return sent

    def test_the_finished_job_ends_on_the_warning_and_the_notification_carries_it(self) -> None:
        self.imaged(self.job_id)
        self.ripped(self.job_id, BROTHER_BEAR_2_LOG)
        sent = self.finish()
        last = self.conn.execute(
            "SELECT level, message FROM job_logs WHERE job_id = ? ORDER BY rowid DESC LIMIT 1", (self.job_id,)
        ).fetchone()
        self.assertEqual(last["level"], "WARNING")
        self.assertIn("Finished, but not cleanly. The film has 3 gap(s)", last["message"])
        self.assertEqual(sent[0][2], "Auto-Ripper: finished with gaps")
        self.assertIn("3 gap(s)", sent[0][3])

    def test_a_clean_job_finishes_as_before(self) -> None:
        sent = self.finish()
        self.assertEqual(sent[0][2], "Auto-Ripper: finished")
        self.assertNotIn("gap", self.job_log())


if __name__ == "__main__":
    unittest.main()
