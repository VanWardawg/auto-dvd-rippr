import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autorippr.config import AppConfig
from autorippr.db import open_db
from autorippr.state import can_transition, create_job, get_job, transition_chain
from autorippr import transcode
from autorippr.transcode import (
    TEMP_MARKER,
    TranscodeError,
    build_ffmpeg_command,
    quality_args,
    target_codec_name,
    transcode_job_outputs,
)


def make_config(root: Path, **overrides) -> AppConfig:
    cfg = AppConfig(
        tmdb_api_key="test",
        makemkv_path="makemkvcon64.exe",
        ffmpeg_path="ffmpeg.exe",
        ffprobe_path="ffprobe.exe",
        staging_root=str(root),
        nas_root=str(root / "nas"),
        db_path=str(root / "autorippr.db"),
        log_path=str(root / "autorippr.log"),
        transcode_enabled=True,
    )
    return dataclasses.replace(cfg, **overrides)


def job_in_transcoding(conn) -> str:
    job_id = create_job(conn, disc_label="DISC", media_type="movie")
    transition_chain(conn, job_id, ["ripping", "identifying", "renaming", "transcoding"])
    return job_id


def add_output(conn, job_id: str, path: Path, status: str = "pending") -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 1024)
    cur = conn.execute(
        "INSERT INTO outputs (job_id, local_path, transfer_status) VALUES (?,?,?)",
        (job_id, str(path), status),
    )
    conn.commit()
    return int(cur.lastrowid)


def fake_encode(conn, cfg, job_id, cmd, **_kwargs):
    """Stand in for ffmpeg: write the temp file named last on the command line."""
    Path(cmd[-1]).write_bytes(b"y" * 256)


class EncoderTests(unittest.TestCase):
    def test_codec_families(self) -> None:
        self.assertEqual(target_codec_name("libx265"), "hevc")
        self.assertEqual(target_codec_name("hevc_nvenc"), "hevc")
        self.assertEqual(target_codec_name("libx264"), "h264")
        self.assertEqual(target_codec_name("h264_qsv"), "h264")
        self.assertEqual(target_codec_name("libsvtav1"), "av1")
        self.assertIsNone(target_codec_name("mpeg2video"))

    def test_quality_flag_per_encoder(self) -> None:
        self.assertEqual(quality_args("libx265", 20), ["-crf", "20"])
        self.assertIn("-cq", quality_args("hevc_nvenc", 24))
        self.assertEqual(quality_args("hevc_qsv", 22), ["-global_quality", "22"])

    def test_mkv_keeps_audio_and_subtitles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cmd = build_ffmpeg_command(cfg, Path("in.mkv"), Path("out.transcoding.mkv"))
            self.assertIn("0:a?", cmd)
            self.assertIn("0:s?", cmd)
            self.assertEqual(cmd[-1], "out.transcoding.mkv")
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx265")
            self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p10le")

    def test_mp4_leaves_out_bitmap_subtitles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp), transcode_container="mp4")
            cmd = build_ffmpeg_command(cfg, Path("in.mkv"), Path("out.transcoding.mp4"))
            self.assertNotIn("0:s?", cmd)
            self.assertEqual(cmd[cmd.index("-f") + 1], "mp4")


    def test_m4v_is_written_by_the_mp4_muxer(self) -> None:
        # ffmpeg has no "m4v" output format; asking for one fails every encode.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp), transcode_container="m4v", transcode_video_codec="libx265")
            cmd = build_ffmpeg_command(cfg, Path("in.mkv"), Path("out.transcoding.m4v"))
            self.assertEqual(cmd[cmd.index("-f") + 1], "mp4")
            self.assertNotIn("0:s?", cmd)
            self.assertEqual(cmd[cmd.index("-tag:v") + 1], "hvc1")


class StateTests(unittest.TestCase):
    def test_transcoding_sits_between_renaming_and_copying(self) -> None:
        self.assertTrue(can_transition("renaming", "transcoding"))
        self.assertTrue(can_transition("transcoding", "copying"))
        self.assertTrue(can_transition("error", "transcoding"))
        # Turning transcoding off must still let renaming go straight on.
        self.assertTrue(can_transition("renaming", "copying"))


class TranscodeStageTests(unittest.TestCase):
    def test_disabled_does_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root, transcode_enabled=False)
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                add_output(conn, job_id, root / "jobs" / job_id / "finalized" / "M (2001)" / "M (2001).mkv")
                with patch.object(transcode, "_run_ffmpeg") as run:
                    result = transcode_job_outputs(conn, cfg, job_id)
                run.assert_not_called()
                self.assertEqual(result["encoded"], [])
            finally:
                conn.close()

    def test_encodes_in_place_for_mkv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                movie = root / "jobs" / job_id / "finalized" / "M (2001)" / "M (2001).mkv"
                add_output(conn, job_id, movie)
                with patch.object(transcode, "_probe", return_value=("mpeg2video", 5400.0)), patch.object(
                    transcode, "_run_ffmpeg", side_effect=fake_encode
                ):
                    result = transcode_job_outputs(conn, cfg, job_id)
                self.assertEqual(len(result["encoded"]), 1)
                self.assertEqual(movie.read_bytes(), b"y" * 256)
                self.assertEqual(list(movie.parent.glob(f"*{TEMP_MARKER}*")), [])
            finally:
                conn.close()

    def test_mp4_updates_the_output_row_and_removes_the_mkv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root, transcode_container="mp4")
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                movie = root / "jobs" / job_id / "finalized" / "M (2001)" / "M (2001).mkv"
                out_id = add_output(conn, job_id, movie)
                with patch.object(transcode, "_probe", return_value=("mpeg2video", 5400.0)), patch.object(
                    transcode, "_run_ffmpeg", side_effect=fake_encode
                ):
                    transcode_job_outputs(conn, cfg, job_id)
                row = conn.execute("SELECT local_path FROM outputs WHERE id = ?", (out_id,)).fetchone()
                self.assertEqual(Path(row["local_path"]), movie.with_suffix(".mp4"))
                self.assertTrue(movie.with_suffix(".mp4").exists())
                self.assertFalse(movie.exists())
            finally:
                conn.close()

    def test_m4v_names_the_output_m4v(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root, transcode_container="m4v")
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                movie = root / "jobs" / job_id / "finalized" / "M (2001).mkv"
                out_id = add_output(conn, job_id, movie)
                with patch.object(transcode, "_probe", return_value=("mpeg2video", 5400.0)), patch.object(
                    transcode, "_run_ffmpeg", side_effect=fake_encode
                ):
                    transcode_job_outputs(conn, cfg, job_id)
                row = conn.execute("SELECT local_path FROM outputs WHERE id = ?", (out_id,)).fetchone()
                self.assertEqual(Path(row["local_path"]), movie.with_suffix(".m4v"))
                self.assertTrue(movie.with_suffix(".m4v").exists())
                self.assertFalse(movie.exists())
            finally:
                conn.close()

    def test_resume_skips_files_already_in_the_target_codec(self) -> None:
        """A resumed job must not encode a file twice and lose quality doing it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                add_output(conn, job_id, root / "jobs" / job_id / "finalized" / "M (2001)" / "M (2001).mkv")
                with patch.object(transcode, "_probe", return_value=("hevc", 5400.0)), patch.object(
                    transcode, "_run_ffmpeg"
                ) as run:
                    result = transcode_job_outputs(conn, cfg, job_id)
                run.assert_not_called()
                self.assertEqual(len(result["skipped"]), 1)
            finally:
                conn.close()

    def test_failed_encode_leaves_the_finalized_file_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                movie = root / "jobs" / job_id / "finalized" / "M (2001)" / "M (2001).mkv"
                add_output(conn, job_id, movie)

                def half_written_then_fail(conn, cfg, job_id, cmd, **_kwargs):
                    Path(cmd[-1]).write_bytes(b"partial")
                    raise TranscodeError("ffmpeg exited with code 1")

                with patch.object(transcode, "_probe", return_value=("mpeg2video", 5400.0)), patch.object(
                    transcode, "_run_ffmpeg", side_effect=half_written_then_fail
                ):
                    with self.assertRaises(TranscodeError):
                        transcode_job_outputs(conn, cfg, job_id)
                self.assertEqual(movie.read_bytes(), b"x" * 1024)
                self.assertEqual(list(movie.parent.glob(f"*{TEMP_MARKER}*")), [])
            finally:
                conn.close()

    def test_outputs_already_copied_are_not_touched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            conn = open_db(cfg.db_path)
            try:
                job_id = job_in_transcoding(conn)
                add_output(conn, job_id, root / "jobs" / job_id / "finalized" / "a.mkv", status="copied")
                with patch.object(transcode, "_probe") as probe, patch.object(transcode, "_run_ffmpeg") as run:
                    transcode_job_outputs(conn, cfg, job_id)
                probe.assert_not_called()
                run.assert_not_called()
            finally:
                conn.close()


class PipelineTests(unittest.TestCase):
    def test_renaming_goes_through_transcoding_when_enabled(self) -> None:
        from autorippr.pipeline import run_pipeline_for_job

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root)
            conn = open_db(cfg.db_path)
            try:
                job_id = create_job(conn, disc_label="DISC", media_type="movie")
                transition_chain(conn, job_id, ["ripping", "identifying", "renaming"])
                with patch("autorippr.pipeline.finalize_job_outputs"), patch(
                    "autorippr.pipeline.transcode_job_outputs", return_value={"encoded": [], "skipped": []}
                ) as tc, patch(
                    "autorippr.pipeline.transfer_job_outputs",
                    return_value={"job_id": job_id, "copied": [], "errors": []},
                ):
                    run_pipeline_for_job(conn, cfg, job_id)
                tc.assert_called_once()
                self.assertEqual(get_job(conn, job_id)["status"], "done")
                stages = [
                    r["to_status"]
                    for r in conn.execute(
                        "SELECT to_status FROM job_logs WHERE job_id = ? AND to_status IS NOT NULL ORDER BY id",
                        (job_id,),
                    )
                ]
                self.assertIn("transcoding", stages)
            finally:
                conn.close()

    def test_renaming_skips_transcoding_when_disabled(self) -> None:
        from autorippr.pipeline import run_pipeline_for_job

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(root, transcode_enabled=False)
            conn = open_db(cfg.db_path)
            try:
                job_id = create_job(conn, disc_label="DISC", media_type="movie")
                transition_chain(conn, job_id, ["ripping", "identifying", "renaming"])
                with patch("autorippr.pipeline.finalize_job_outputs"), patch(
                    "autorippr.pipeline.transcode_job_outputs"
                ) as tc, patch(
                    "autorippr.pipeline.transfer_job_outputs",
                    return_value={"job_id": job_id, "copied": [], "errors": []},
                ):
                    run_pipeline_for_job(conn, cfg, job_id)
                tc.assert_not_called()
                self.assertEqual(get_job(conn, job_id)["status"], "done")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
