import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import fenetre.launch_workflow as launch_workflow
from fenetre.launch_workflow import (
    _local_rtsp_ffmpeg_command,
    due_launch_actions,
    load_launch_state,
    run_due_launch_actions,
    save_launch_state,
)


def _workflow_config(state_dir, **workflow):
    base = {
        "enabled": True,
        "dry_run": False,
        "state_file": os.path.join(state_dir, "launch_workflow_state.json"),
        "default_pre_seconds": 60,
        "default_post_seconds": 120,
        "schedule_events": [
            {
                "id": "f9",
                "name": "Falcon 9",
                "net": "2026-07-21T12:00:00Z",
                "pad": {"location": {"name": "Vandenberg SFB"}},
            }
        ],
        "plans": {
            "vandenberg": {
                "match": {"locations": ["Vandenberg"]},
                "cameras": {"cam1": {"preset": "pad"}},
            }
        },
    }
    base.update(workflow)
    return {"global": {"launch_workflow": base}, "cameras": {"cam1": {}}}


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


class ScheduleCacheTest(unittest.TestCase):
    URL = "https://schedule.invalid/upcoming"

    def setUp(self):
        launch_workflow._schedule_cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.config = _workflow_config(
            self.tmp.name, schedule_events=None, schedule_url=self.URL
        )
        del self.config["global"]["launch_workflow"]["schedule_events"]
        self.workflow = self.config["global"]["launch_workflow"]

    def tearDown(self):
        launch_workflow._schedule_cache.clear()
        self.tmp.cleanup()

    def _response(self, events):
        response = MagicMock()
        response.json.return_value = {"results": events}
        response.raise_for_status.return_value = None
        return response

    def test_downloads_once_per_refresh_interval_and_survives_failures(self):
        event = {"id": "f9", "name": "Falcon 9", "net": "2026-07-21T12:00:00Z"}
        with patch.object(
            launch_workflow.requests, "get", return_value=self._response([event])
        ) as get:
            first = launch_workflow._source_events(self.workflow, self.config)
            second = launch_workflow._source_events(self.workflow, self.config)
        self.assertEqual(get.call_count, 1)
        self.assertEqual([e["id"] for e in first], ["f9"])
        self.assertEqual(first, second)

        # After a restart (memory cache gone) and with the API down, the copy
        # on disk is still used.
        launch_workflow._schedule_cache.clear()
        cache_path = os.path.join(self.tmp.name, "launch_schedule_cache.json")
        with open(cache_path) as f:
            on_disk = json.load(f)
        on_disk["fetched_at"] = time.time() - 10_000
        with open(cache_path, "w") as f:
            json.dump(on_disk, f)
        with patch.object(
            launch_workflow.requests, "get", side_effect=TimeoutError("slow")
        ):
            events = launch_workflow._source_events(self.workflow, self.config)
        self.assertEqual([e["id"] for e in events], ["f9"])

    def test_no_cache_and_download_fails_raises(self):
        with patch.object(
            launch_workflow.requests, "get", side_effect=TimeoutError("slow")
        ):
            with self.assertRaises(TimeoutError):
                launch_workflow._source_events(self.workflow, self.config)


class ActionTimingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = _workflow_config(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_setup_action_expires_when_window_is_over(self):
        at = lambda h, m: datetime(2026, 7, 21, h, m, tzinfo=timezone.utc)
        self.assertEqual(
            [a["kind"] for a in due_launch_actions(self.config, now=at(12, 1))],
            ["goto_preset"],
        )
        # Window was 11:59-12:02; a state reset hours later mustn't aim the
        # camera for a launch that already happened.
        self.assertEqual(due_launch_actions(self.config, now=at(15, 0)), [])

    def test_failing_action_gives_up_after_three_attempts(self):
        now = datetime(2026, 7, 21, 12, 0, tzinfo=timezone.utc)
        with patch.object(
            launch_workflow,
            "execute_launch_action",
            side_effect=RuntimeError("camera offline"),
        ) as execute:
            for _ in range(5):
                run_due_launch_actions(self.config, now=now)
        self.assertEqual(execute.call_count, 3)
        state = load_launch_state(self.config)
        failure = state["failures"]["f9:vandenberg:cam1:goto_preset"]
        self.assertEqual(failure["count"], 3)
        self.assertIn("camera offline", failure["last_error"])

    def test_state_not_rewritten_when_nothing_is_due(self):
        now = datetime(2026, 7, 21, 9, 0, tzinfo=timezone.utc)
        run_due_launch_actions(self.config, now=now)
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp.name, "launch_workflow_state.json"))
        )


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
