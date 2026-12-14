import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import fenetre.launch_workflow as launch_workflow
from fenetre.launch_workflow import (
    RTLS_LANDING_DELAY_S,
    _action_context,
    _local_rtsp_recorders,
    normalize_launch_event,
    run_due_launch_actions,
    supervise_local_rtsp_recorders,
)

LAUNCH = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)
LANDING = LAUNCH + timedelta(seconds=RTLS_LANDING_DELAY_S)


def ll2_event(when, landing_type):
    """A Launch Library 2 (mode=detailed) entry with one booster landing."""
    stages = []
    if landing_type:
        stages = [{"landing": {"type": {"abbrev": landing_type}}}]
    return {
        "id": "f9",
        "name": "Falcon 9 | Test",
        "net": when.isoformat(),
        "pad": {"location": {"name": "Vandenberg SFB"}},
        "rocket": {"launcher_stage": stages},
    }


class LaunchHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        patcher = patch.object(
            launch_workflow,
            "execute_launch_action",
            side_effect=lambda config, action, **kw: self.calls.append(
                (action["kind"], action["event"]["id"])
            )
            or {"ok": True},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, events):
        self.config = {
            "global": {
                "work_dir": self.tmp.name,
                "launch_workflow": {
                    "enabled": True,
                    "dry_run": False,
                    "state_file": os.path.join(self.tmp.name, "state.json"),
                    "schedule_events": events,
                    "plans": {
                        "vandenberg": {
                            "match": {"locations": ["Vandenberg"]},
                            "pre_seconds": 60,
                            "post_seconds": 180,
                            "cameras": {
                                "cam1": {
                                    "preset": "3",
                                    "record": {
                                        "start_command": ["true"],
                                        "stop_command": ["true"],
                                    },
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


class RtlsLandingTest(LaunchHarness):
    def test_rtls_launch_records_the_landing_with_the_same_cameras_and_preset(self):
        self.configure([ll2_event(LAUNCH, "RTLS")])
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.assertEqual(
            sorted(self.calls), [("goto_preset", "f9"), ("record_start", "f9")]
        )
        self.run_at(LAUNCH + timedelta(seconds=181))
        self.assertEqual(self.calls, [("record_stop", "f9")])
        # Nothing between the launch window and the landing window.
        self.run_at(LANDING - timedelta(seconds=61))
        self.assertEqual(self.calls, [])
        self.run_at(LANDING - timedelta(seconds=59))
        self.assertEqual(
            sorted(self.calls),
            [("goto_preset", "f9-landing"), ("record_start", "f9-landing")],
        )
        self.run_at(LANDING + timedelta(seconds=181))
        self.assertEqual(self.calls, [("record_stop", "f9-landing")])

    def test_droneship_or_unknown_landing_records_only_the_launch(self):
        for landing_type in ("ASDS", None):
            with self.subTest(landing_type=landing_type):
                self.configure([ll2_event(LAUNCH, landing_type)])
                self.run_at(LAUNCH - timedelta(seconds=30))
                self.run_at(LAUNCH + timedelta(seconds=181))
                self.run_at(LANDING - timedelta(seconds=30))
                self.assertEqual(self.calls, [])

    def test_landing_event_name_and_file_say_landing(self):
        events = launch_workflow._events_from_raw([ll2_event(LAUNCH, "RTLS")])
        landing = [event for event in events if event["id"] == "f9-landing"]
        self.assertEqual(len(landing), 1)
        self.assertEqual(landing[0]["name"], "Falcon 9 | Test (landing)")
        self.assertEqual(landing[0]["launch_timestamp"], LANDING.timestamp())
        context = _action_context(landing[0], "vandenberg", "cam1", {})
        self.assertEqual(
            launch_workflow._render_template(
                "/data/launches/{launch_id}/{launch_id}-{camera}.mp4", context
            ),
            "/data/launches/f9-landing/f9-landing-cam1.mp4",
        )

    def test_landing_type_is_read_from_launch_library(self):
        self.assertEqual(
            normalize_launch_event(ll2_event(LAUNCH, "RTLS"))["landing"], "RTLS"
        )
        self.assertEqual(normalize_launch_event(ll2_event(LAUNCH, None))["landing"], "")
        # Falcon Heavy: the side boosters come back, the core does not.
        heavy = ll2_event(LAUNCH, "ASDS")
        heavy["rocket"]["launcher_stage"].append(
            {"landing": {"type": {"abbrev": "RTLS"}}}
        )
        self.assertEqual(normalize_launch_event(heavy)["landing"], "RTLS")


class OverlappingWindowsMergeTest(LaunchHarness):
    """When the landing window would overlap the launch window, two recordings
    would mean two streams from one camera and the launch's stop cutting the
    landing. The launch window is stretched to the landing window's end."""

    def configure_overlap(self, pre, post):
        self.configure([ll2_event(LAUNCH, "RTLS")])
        plan = self.config["global"]["launch_workflow"]["plans"]["vandenberg"]
        plan["pre_seconds"], plan["post_seconds"] = pre, post
        plan["cameras"]["cam1"]["record"].update(
            {"download_command": ["true"], "download_delay_seconds": 120}
        )

    def test_window_ending_before_the_landing_is_stretched_through_it(self):
        self.configure_overlap(300, 300)
        merged_end = LANDING + timedelta(seconds=300)
        self.run_at(LAUNCH - timedelta(seconds=290))
        self.assertEqual(
            sorted(self.calls), [("goto_preset", "f9"), ("record_start", "f9")]
        )
        self.run_at(LAUNCH + timedelta(seconds=301))
        self.assertEqual(self.calls, [])
        self.run_at(merged_end - timedelta(seconds=1))
        self.assertEqual(self.calls, [])
        self.run_at(merged_end + timedelta(seconds=1))
        self.assertEqual(self.calls, [("record_stop", "f9")])
        self.run_at(merged_end + timedelta(seconds=121))
        self.assertEqual(self.calls, [("download_recording", "f9")])

    def test_merged_launch_has_one_window_on_the_dashboard(self):
        self.configure_overlap(60, 600)
        preview = launch_workflow.preview_launch_workflow(
            self.config, now=LAUNCH - timedelta(hours=1)
        )
        self.assertEqual([event["id"] for event in preview["events"]], ["f9"])
        plan = preview["events"][0]["plans"][0]
        self.assertEqual(plan["post_seconds"], 600 + RTLS_LANDING_DELAY_S)

    def test_merged_window_sets_the_recording_length(self):
        self.configure_overlap(300, 300)
        workflow = self.config["global"]["launch_workflow"]
        event = launch_workflow._events_from_raw(workflow["schedule_events"])[0]
        window = launch_workflow._record_window(
            self.config, workflow, workflow["plans"]["vandenberg"], event
        )
        self.assertEqual(window["stop_utc"], LANDING + timedelta(seconds=300))

    def test_separate_landing_shows_on_the_dashboard(self):
        self.configure([ll2_event(LAUNCH, "RTLS")])
        preview = launch_workflow.preview_launch_workflow(
            self.config, now=LAUNCH - timedelta(hours=1)
        )
        self.assertEqual(
            [event["id"] for event in preview["events"]], ["f9", "f9-landing"]
        )


class RtlsDownloadsWaitForLandingTest(LaunchHarness):
    """SD-card downloads run one by one inside the launch loop. On an RTLS
    launch they must wait until the landing is recorded, or they hold the
    loop while the landing recording should start."""

    def configure_downloads(self, landing_type):
        self.configure([ll2_event(LAUNCH, landing_type)])
        record = self.config["global"]["launch_workflow"]["plans"]["vandenberg"][
            "cameras"
        ]["cam1"]["record"]
        record.update({"download_command": ["true"], "download_delay_seconds": 120})

    def downloads_at(self, when):
        self.run_at(when)
        return [call for call in self.calls if call[0] == "download_recording"]

    def test_rtls_launch_downloads_after_the_landing_window(self):
        self.configure_downloads("RTLS")
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.assertEqual(self.downloads_at(LAUNCH + timedelta(seconds=301)), [])
        self.assertEqual(self.downloads_at(LANDING + timedelta(seconds=181)), [])
        self.assertEqual(
            sorted(self.downloads_at(LANDING + timedelta(seconds=301))),
            [("download_recording", "f9"), ("download_recording", "f9-landing")],
        )

    def test_droneship_launch_downloads_as_before(self):
        self.configure_downloads("ASDS")
        self.run_at(LAUNCH - timedelta(seconds=30))
        self.assertEqual(
            self.downloads_at(LAUNCH + timedelta(seconds=301)),
            [("download_recording", "f9")],
        )


class ShortHoldExtendsLocalRecordingTest(LaunchHarness):
    """ffmpeg runs with a fixed -t from the original window. On a short hold
    the stop moves with the launch, so the recorder's end must move too, or
    the supervisor won't restart ffmpeg when it exits at the old end."""

    def tearDown(self):
        _local_rtsp_recorders.clear()

    def test_hold_moves_the_recorder_end_and_the_supervisor_records_on(self):
        self.configure([ll2_event(LAUNCH, "ASDS")])
        self.run_at(LAUNCH - timedelta(seconds=30))
        old_end = LAUNCH.timestamp() + 180 + 300
        exited = MagicMock()
        exited.poll.return_value = 0
        exited.returncode = 0
        _local_rtsp_recorders["f9:vandenberg:cam1"] = {
            "process": exited,
            "path": "/tmp/f9-cam1.mp4",
            "paths": ["/tmp/f9-cam1.mp4"],
            "base_path": "/tmp/f9-cam1.mp4",
            "part": 1,
            "source_url": "rtsp://cam",
            "record": {},
            "ends_at": old_end,
            "camera": "cam1",
        }
        # A recorder for another launch must not move.
        _local_rtsp_recorders["other:vandenberg:cam1"] = {"ends_at": 123.0}

        held = LAUNCH + timedelta(minutes=10)
        self.configure([ll2_event(held, "ASDS")])
        self.run_at(LAUNCH + timedelta(minutes=1))
        self.assertEqual(
            _local_rtsp_recorders["f9:vandenberg:cam1"]["ends_at"], old_end + 600
        )
        self.assertEqual(
            _local_rtsp_recorders["other:vandenberg:cam1"]["ends_at"], 123.0
        )

        # ffmpeg exits at the old end; the supervisor starts the next part.
        with patch.object(
            launch_workflow,
            "_start_local_rtsp_process",
            return_value=(MagicMock(), ["ffmpeg"]),
        ) as start:
            restarted = supervise_local_rtsp_recorders(now_ts=old_end + 1)
        _local_rtsp_recorders.pop("other:vandenberg:cam1")
        self.assertEqual([item["part"] for item in restarted], [2])
        self.assertEqual(start.call_args.args[3], 599)


if __name__ == "__main__":
    unittest.main()
