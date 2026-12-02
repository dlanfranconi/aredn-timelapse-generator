import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import fenetre.launch_workflow as launch_workflow
from fenetre.launch_workflow import load_launch_state, run_due_launch_actions

LAUNCH = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)


class RescheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work_dir = self.tmp.name
        self.calls = []
        patcher = patch.object(
            launch_workflow,
            "execute_launch_action",
            side_effect=lambda config, action, **kw: self.calls.append(action["kind"])
            or {"ok": True},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.set_launch(LAUNCH)

    def set_launch(self, when, present=True):
        events = (
            [
                {
                    "id": "f9",
                    "name": "Falcon 9 | Test",
                    "net": when.isoformat(),
                    "pad": {"location": {"name": "Vandenberg SFB"}},
                }
            ]
            if present
            else []
        )
        self.config = {
            "global": {
                "work_dir": self.work_dir,
                "launch_workflow": {
                    "enabled": True,
                    "dry_run": False,
                    "state_file": os.path.join(self.work_dir, "state.json"),
                    "schedule_events": events,
                    "plans": {
                        "vandenberg": {
                            "match": {"locations": ["Vandenberg"]},
                            "pre_seconds": 60,
                            "post_seconds": 180,
                            "cameras": {
                                "cam1": {
                                    "record": {
                                        "start_command": ["true"],
                                        "stop_command": ["true"],
                                    }
                                }
                            },
                        }
                    },
                },
            },
            "cameras": {"cam1": {}},
        }

    def run_at(self, when):
        self.calls.clear()
        return run_due_launch_actions(self.config, now=when)

    def footage(self):
        path = os.path.join(self.work_dir, "launches", "f9", "f9-cam1.mp4")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * 100)
        return path

    def state(self):
        return load_launch_state(self.config)

    def test_scrub_while_recording_stops_deletes_and_records_again(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.assertEqual(self.calls, ["record_start"])
        clip = self.footage()

        new_launch = LAUNCH + timedelta(days=1)
        self.set_launch(new_launch)
        result = self.run_at(LAUNCH + timedelta(seconds=30))
        self.assertEqual(self.calls, ["record_stop"])
        self.assertFalse(os.path.exists(clip))
        self.assertEqual(result["launch_changes"][0]["change"], "rescheduled")
        state = self.state()
        self.assertEqual(state["actions"], {})
        self.assertEqual(state.get("launch_attempts"), {})
        self.assertEqual(len(state["launch_resets"]), 1)

        self.run_at(new_launch - timedelta(seconds=30))
        self.assertEqual(self.calls, ["record_start"])

    def test_short_hold_while_recording_keeps_recording(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        clip = self.footage()
        held = LAUNCH + timedelta(minutes=5)
        self.set_launch(held)
        result = self.run_at(LAUNCH + timedelta(minutes=1))
        self.assertEqual(self.calls, [])
        self.assertEqual(result["launch_changes"], [])
        self.assertTrue(os.path.exists(clip))
        self.assertEqual(
            self.state()["launch_attempts"]["f9"]["launch_timestamp"],
            held.timestamp(),
        )
        # The old stop time passes without stopping; the new one stops.
        self.run_at(LAUNCH + timedelta(seconds=200))
        self.assertEqual(self.calls, [])
        self.run_at(held + timedelta(seconds=181))
        self.assertEqual(self.calls, ["record_stop"])

    def test_new_time_after_recording_ended_records_again(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.run_at(LAUNCH + timedelta(seconds=181))
        self.assertEqual(self.calls, ["record_stop"])
        clip = self.footage()
        later = LAUNCH + timedelta(minutes=10)
        self.set_launch(later)
        self.run_at(LAUNCH + timedelta(minutes=5))
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(clip))
        self.run_at(later - timedelta(seconds=30))
        self.assertEqual(self.calls, ["record_start"])

    def test_late_update_after_new_window_started_changes_nothing(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.run_at(LAUNCH + timedelta(seconds=181))
        clip = self.footage()
        self.set_launch(LAUNCH + timedelta(minutes=20))
        self.run_at(LAUNCH + timedelta(minutes=21))
        self.assertTrue(os.path.exists(clip))
        self.assertIn("f9", self.state()["launch_attempts"])

    def test_launch_dropping_off_schedule_stops_but_keeps_footage(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        clip = self.footage()
        self.set_launch(LAUNCH, present=False)
        self.run_at(LAUNCH + timedelta(minutes=5))
        self.assertEqual(self.calls, [])
        self.run_at(LAUNCH + timedelta(minutes=16))
        self.assertEqual(self.calls, ["record_stop"])
        self.assertTrue(os.path.exists(clip))
        self.run_at(LAUNCH + timedelta(minutes=17))
        self.assertEqual(self.calls, [])

    def test_dry_run_never_resets(self):
        self.run_at(LAUNCH - timedelta(seconds=30))
        clip = self.footage()
        self.config["global"]["launch_workflow"]["dry_run"] = True
        self.set_launch(LAUNCH + timedelta(days=1))
        self.config["global"]["launch_workflow"]["dry_run"] = True
        self.run_at(LAUNCH + timedelta(seconds=30))
        self.assertTrue(os.path.exists(clip))


class NearLaunchRefreshTest(unittest.TestCase):
    def test_refresh_is_faster_only_around_matching_launches(self):
        workflow = {
            "plans": {
                "v": {"match": {"locations": ["Vandenberg"]}, "post_seconds": 180}
            }
        }
        raw = {
            "results": [
                {
                    "id": "a",
                    "name": "A",
                    "net": LAUNCH.isoformat(),
                    "pad": {"location": {"name": "Vandenberg SFB"}},
                },
                {
                    "id": "b",
                    "name": "B",
                    "net": (LAUNCH + timedelta(hours=5)).isoformat(),
                    "pad": {"location": {"name": "Cape Canaveral"}},
                },
            ]
        }
        near = launch_workflow._near_matching_launch
        ts = LAUNCH.timestamp()
        self.assertTrue(near(workflow, raw, ts - 20 * 60))
        self.assertTrue(near(workflow, raw, ts + 5 * 60))
        self.assertFalse(near(workflow, raw, ts - 2 * 3600))
        self.assertFalse(near(workflow, raw, ts + 5 * 3600))


if __name__ == "__main__":
    unittest.main()
