import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from fenetre.timelapse import (
    apply_target_size_cap,
    create_incremental_hls_timelapse,
    create_timelapse,
)


class TestTimelapse(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch("fenetre.timelapse.subprocess.run")
    @patch("fenetre.timelapse.get_image_dimensions", return_value=(1920, 1080))
    @patch("fenetre.timelapse.is_raspberry_pi", return_value=False)
    def test_create_timelapse_ffmpeg_args_not_pi(
        self, mock_is_pi, mock_get_dims, mock_subprocess_run
    ):
        # Create a dummy directory with some jpg files
        for i in range(10):
            with open(os.path.join(self.temp_dir.name, f"test_{i}.jpg"), "w") as f:
                f.write("test")

        # Call the function
        create_timelapse(
            self.temp_dir.name,
            overwrite=True,
            two_pass=False,
            log_dir=self.temp_dir.name,
        )

        # Check that ffmpeg was called with the correct arguments
        self.assertTrue(mock_subprocess_run.called)
        args, kwargs = mock_subprocess_run.call_args
        self.assertIn("-c:v", args[0])
        self.assertIn("libvpx-vp9", args[0])
        self.assertIn(".mp4", args[0][-1])

    @patch("fenetre.timelapse.subprocess.run")
    @patch("fenetre.timelapse.get_image_dimensions", return_value=(3840, 2160))
    @patch("fenetre.timelapse.is_raspberry_pi", return_value=False)
    def test_create_timelapse_respects_framerate_and_size_caps(
        self, mock_is_pi, mock_get_dims, mock_subprocess_run
    ):
        for i in range(1300):
            with open(os.path.join(self.temp_dir.name, f"test_{i}.jpg"), "w") as f:
                f.write("test")

        create_timelapse(
            self.temp_dir.name,
            overwrite=True,
            two_pass=False,
            log_dir=self.temp_dir.name,
            framerate=30,
            max_width=1280,
            max_height=720,
        )

        args, kwargs = mock_subprocess_run.call_args
        self.assertEqual(args[0][args[0].index("-framerate") + 1], "30")
        self.assertIn("scale=-2:720,format=yuv420p", args[0])

    @patch("fenetre.timelapse.subprocess.run")
    @patch("fenetre.timelapse.get_image_dimensions", return_value=(3840, 2160))
    @patch("fenetre.timelapse.is_raspberry_pi", return_value=False)
    def test_create_incremental_hls_timelapse_uses_size_caps(
        self, mock_is_pi, mock_get_dims, mock_subprocess_run
    ):
        for i in range(3):
            with open(os.path.join(self.temp_dir.name, f"test_{i}.jpg"), "w") as f:
                f.write("test")

        create_incremental_hls_timelapse(
            self.temp_dir.name,
            log_dir=self.temp_dir.name,
            framerate=30,
            max_width=1280,
            max_height=720,
        )

        args, kwargs = mock_subprocess_run.call_args
        self.assertEqual(args[0][args[0].index("-r") + 1], "30")
        self.assertIn("scale=-2:720,format=yuv420p", args[0])
        self.assertEqual(args[0][args[0].index("-crf") + 1], "26")

    @patch("fenetre.timelapse.subprocess.run")
    @patch("fenetre.timelapse.get_image_dimensions", return_value=(1920, 1080))
    @patch("fenetre.timelapse.is_raspberry_pi", return_value=True)
    def test_create_timelapse_ffmpeg_args_pi(
        self, mock_is_pi, mock_get_dims, mock_subprocess_run
    ):
        # Create a dummy directory with some jpg files
        for i in range(10):
            with open(os.path.join(self.temp_dir.name, f"test_{i}.jpg"), "w") as f:
                f.write("test")

        # Call the function
        create_timelapse(
            self.temp_dir.name,
            overwrite=True,
            two_pass=False,
            log_dir=self.temp_dir.name,
        )

        # Check that ffmpeg was called with the correct arguments
        self.assertTrue(mock_subprocess_run.called)
        args, kwargs = mock_subprocess_run.call_args
        self.assertIn("-c:v", args[0])
        self.assertIn("h264_v4l2m2m", args[0])
        self.assertIn(".mp4", args[0][-1])


class TestApplyTargetSizeCap(unittest.TestCase):
    BASE = ["-c:v", "libx264", "-preset", "medium", "-crf", "28"]

    def _maxrate_kbps(self, args):
        return int(args[args.index("-maxrate") + 1].rstrip("k"))

    def test_caps_bitrate_to_hit_target(self):
        # 1147 frames at 60 fps is ~19 s; 20 MB over that is ~7.7 Mbps, less headroom.
        args = apply_target_size_cap(self.BASE, 1147, 60, 20)
        kbps = self._maxrate_kbps(args)
        self.assertLessEqual(kbps * 1147 / 60 / 8 / 1024, 20)
        self.assertGreater(kbps, 6000)
        self.assertEqual(args[args.index("-bufsize") + 1], f"{kbps * 2}k")
        self.assertEqual(args[: len(self.BASE)], self.BASE)

    def test_few_frames_stay_within_encoder_limits(self):
        # 2 frames at 60 fps is 1/30 s; uncapped this asked libx264 for
        # ~4.4 Gbit/s and ffmpeg exited 222 before encoding anything.
        args = apply_target_size_cap(self.BASE, 2, 60, 600)
        self.assertEqual(self._maxrate_kbps(args), 100_000)
        self.assertEqual(args[args.index("-bufsize") + 1], "200000k")

    def test_replaces_existing_maxrate(self):
        base = self.BASE + ["-maxrate", "6M", "-bufsize", "12M"]
        args = apply_target_size_cap(base, 1440, 60, 20)
        self.assertEqual(args.count("-maxrate"), 1)
        self.assertEqual(args.count("-bufsize"), 1)
        self.assertNotIn("6M", args)

    def test_disabled_when_zero_or_none(self):
        self.assertEqual(apply_target_size_cap(self.BASE, 1000, 60, 0), self.BASE)
        self.assertEqual(apply_target_size_cap(self.BASE, 1000, 60, None), self.BASE)

    def test_skips_hardware_encoder(self):
        base = ["-c:v", "h264_v4l2m2m", "-b:v", "5M"]
        self.assertEqual(apply_target_size_cap(base, 1000, 30, 20), base)

    def test_floor_for_very_long_inputs(self):
        args = apply_target_size_cap(self.BASE, 10_000_000, 60, 20)
        self.assertEqual(self._maxrate_kbps(args), 300)

    @patch("fenetre.timelapse.subprocess.run")
    @patch("fenetre.timelapse.get_image_dimensions", return_value=(2560, 1440))
    @patch("fenetre.timelapse.is_raspberry_pi", return_value=False)
    def test_create_timelapse_passes_cap_to_ffmpeg(self, _pi, _dims, mock_run):
        with tempfile.TemporaryDirectory() as day:
            for i in range(120):
                with open(os.path.join(day, f"img{i:04d}.jpg"), "wb") as f:
                    f.write(b"x" * (i + 1))
            create_timelapse(
                dir=day,
                overwrite=True,
                tmp_dir=day,
                ffmpeg_options=" ".join(self.BASE),
                framerate=60,
                target_size_mb=20,
            )
        cmd = mock_run.call_args_list[-1][0][0]
        self.assertIn("-maxrate", cmd)
        self.assertIn("-crf", cmd)


if __name__ == "__main__":
    unittest.main()
