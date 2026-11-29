import json
import os
import tempfile
import unittest

from fenetre.launch_workflow import (
    _local_rtsp_ffmpeg_command,
    load_launch_state,
    save_launch_state,
)


class LaunchStateFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "launch_workflow_state.json")
        self.config = {"global": {"launch_workflow": {"state_file": self.path}}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_file_is_treated_as_empty_state(self):
        # This is what a crash mid-save left behind; it blocked every launch.
        open(self.path, "w").close()
        self.assertEqual(load_launch_state(self.config), {"actions": {}})
        self.assertFalse(os.path.exists(self.path))

    def test_corrupt_file_is_kept_aside(self):
        with open(self.path, "w") as f:
            f.write('{"actions": {"x": ')
        self.assertEqual(load_launch_state(self.config), {"actions": {}})
        aside = [n for n in os.listdir(self.tmp.name) if ".corrupt-" in n]
        self.assertEqual(len(aside), 1)

    def test_save_round_trip_leaves_no_temp_files(self):
        state = {"actions": {"launch:plan:cam": {"status": "done"}}}
        save_launch_state(self.config, state)
        self.assertEqual(load_launch_state(self.config), state)
        self.assertEqual(os.listdir(self.tmp.name), ["launch_workflow_state.json"])
        with open(self.path) as f:
            self.assertEqual(json.load(f), state)


class LocalRtspRecordingCommandTest(unittest.TestCase):
    def test_records_audio_as_aac_by_default(self):
        cmd = _local_rtsp_ffmpeg_command("rtsp://cam/main", "/x/out.mp4", {}, 60)
        self.assertIn("0:a:0?", cmd)
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertNotIn("-an", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[-1], "/x/out.mp4")

    def test_audio_can_be_turned_off(self):
        cmd = _local_rtsp_ffmpeg_command(
            "rtsp://cam/main", "/x/out.mp4", {"audio": False}, 60
        )
        self.assertIn("-an", cmd)
        self.assertNotIn("0:a:0?", cmd)


if __name__ == "__main__":
    unittest.main()
