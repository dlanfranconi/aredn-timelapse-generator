import json
import unittest.mock
import os
import shutil
import subprocess
import tempfile
import unittest

import fenetre.launch_workflow as launch_workflow

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_clip(path, seconds, size="640x360"):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={size}:rate=10:duration={seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "-y",
            path,
        ],
        check=True,
    )


def _probe(path):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,height",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class FinalizeRecordingSetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_low_res_parts_are_joined_and_reencoded_into_one_file(self):
        base = os.path.join(self.dir, "l1-cam.mp4")
        part2 = os.path.join(self.dir, "l1-cam-part2.mp4")
        _make_clip(base, 3)
        _make_clip(part2, 2)
        self.assertTrue(launch_workflow.finalize_recording_set([base, part2], base, {}))
        self.assertEqual(os.listdir(self.dir), ["l1-cam.mp4"])
        info = _probe(base)
        self.assertAlmostEqual(float(info["format"]["duration"]), 5.0, delta=0.6)
        self.assertEqual(
            sorted(s["codec_type"] for s in info["streams"]), ["audio", "video"]
        )

    def test_full_res_single_file_is_only_remuxed(self):
        base = os.path.join(self.dir, "l1-cam.mp4")
        _make_clip(base, 2, size="1280x960")
        with unittest.mock.patch.object(
            launch_workflow, "combine_recordings"
        ) as combine:
            self.assertTrue(launch_workflow.finalize_recording_set([base], base, {}))
        combine.assert_not_called()

    def test_sd_chunks_are_copied_into_one_file(self):
        pieces = [os.path.join(self.dir, f"l1-cam-sd-0{i}.mp4") for i in (1, 2)]
        for piece in pieces:
            _make_clip(piece, 2, size="1280x720")
        out = os.path.join(self.dir, "l1-cam-sd.mp4")
        self.assertTrue(launch_workflow.combine_recordings(pieces, out, False))
        self.assertEqual(os.listdir(self.dir), ["l1-cam-sd.mp4"])
        self.assertAlmostEqual(float(_probe(out)["format"]["duration"]), 4.0, delta=0.6)


class LaunchHistoryMetadataTest(unittest.TestCase):
    def test_history_shows_launch_name_and_recording_quality(self):
        with tempfile.TemporaryDirectory() as work_dir:
            config = {
                "global": {"work_dir": work_dir, "launch_workflow": {"enabled": True}},
                "cameras": {"Cam-A": {}},
            }
            event = {
                "id": "abc-123",
                "name": "Falcon 9 Block 5 | USSF-380",
                "provider": "SpaceX",
                "launch_time_utc": "2026-11-30T04:22:05+00:00",
                "raw": {"ignored": True},
            }
            launch_workflow.write_launch_metadata(config, event)
            launch_dir = os.path.join(work_dir, "launches", "abc-123")
            for name in ("abc-123-Cam-A.mp4", "abc-123-Cam-A-sd.mp4"):
                with open(os.path.join(launch_dir, name), "wb") as f:
                    f.write(b"x" * 10)
            history = launch_workflow.list_past_launch_recordings(config)
        launch = history["launches"][0]
        self.assertEqual(launch["name"], "Falcon 9 Block 5 | USSF-380")
        self.assertEqual(launch["launch_time_utc"], "2026-11-30T04:22:05+00:00")
        qualities = {r["filename"]: r["quality"] for r in launch["recordings"]}
        self.assertEqual(
            qualities, {"abc-123-Cam-A.mp4": "low", "abc-123-Cam-A-sd.mp4": "high"}
        )
        self.assertEqual({r["camera"] for r in launch["recordings"]}, {"Cam-A"})


class ReolinkSearchMidnightTest(unittest.TestCase):
    def test_window_crossing_midnight_is_searched_per_day(self):
        from datetime import datetime

        start = datetime(2026, 11, 29, 23, 58, 0)
        stop = datetime(2026, 11, 30, 0, 5, 0)
        self.assertEqual(
            launch_workflow._split_at_midnight(start, stop),
            [
                (start, datetime(2026, 11, 29, 23, 59, 59)),
                (datetime(2026, 11, 30, 0, 0, 0), stop),
            ],
        )
        same_day = (datetime(2026, 11, 30, 4, 0), datetime(2026, 11, 30, 4, 6))
        self.assertEqual(launch_workflow._split_at_midnight(*same_day), [same_day])


if __name__ == "__main__":
    unittest.main()
