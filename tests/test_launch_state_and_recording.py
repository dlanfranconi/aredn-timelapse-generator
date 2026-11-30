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

    def test_sd_card_download_stays_due_for_hours(self):
        plan = self.config["global"]["launch_workflow"]["plans"]["vandenberg"]
        plan["cameras"]["cam1"] = {
            "record": {"vendor": "reolink", "manual_record": False}
        }
        at = lambda h, m: datetime(2026, 7, 21, h, m, tzinfo=timezone.utc)
        # Window ends 12:02; a slow pull of other cameras can delay this one.
        self.assertEqual(
            [a["kind"] for a in due_launch_actions(self.config, now=at(15, 0))],
            ["download_recording"],
        )
        self.assertEqual(due_launch_actions(self.config, now=at(19, 0)), [])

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


def _have_ffmpeg():
    import shutil

    return shutil.which("ffmpeg") and shutil.which("ffprobe")


def _probe(path):
    import subprocess

    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
    )
    return json.loads(out.stdout or "{}")


@unittest.skipUnless(_have_ffmpeg(), "ffmpeg not installed")
class FragmentedRecordingTest(unittest.TestCase):
    def setUp(self):
        import subprocess

        self.tmp = tempfile.TemporaryDirectory()
        self.source = os.path.join(self.tmp.name, "source.mkv")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x240:rate=10",
                "-f",
                "lavfi",
                "-i",
                "sine=sample_rate=8000",
                "-t",
                "6",
                "-c:v",
                "libx264",
                "-g",
                "10",
                "-c:a",
                "pcm_mulaw",
                self.source,
            ],
            check=True,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _command(self, out, duration):
        cmd = _local_rtsp_ffmpeg_command(self.source, out, {}, duration)
        # File input instead of RTSP: drop the RTSP-only options.
        for option in ("-rtsp_transport", "-timeout"):
            i = cmd.index(option)
            del cmd[i : i + 2]
        cmd.insert(cmd.index("-i"), "-re")  # read at real-time speed
        return cmd

    def test_killed_recording_is_still_playable_and_finalizes(self):
        import signal
        import subprocess

        out = os.path.join(self.tmp.name, "rec.mp4")
        process = subprocess.Popen(
            self._command(out, 6),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(3.5)
        process.send_signal(signal.SIGKILL)  # no chance to write a trailer
        process.wait()

        killed = _probe(out)
        self.assertGreater(float(killed["format"]["duration"]), 1.0)

        self.assertTrue(launch_workflow.finalize_recording(out))
        final = _probe(out)
        self.assertEqual(
            sorted(s["codec_type"] for s in final["streams"]), ["audio", "video"]
        )
        self.assertFalse(os.path.exists(out + ".finalize-tmp"))


class RecorderSupervisorTest(unittest.TestCase):
    def tearDown(self):
        launch_workflow._local_rtsp_recorders.clear()

    def _recorder(self, returncode, ends_in):
        process = MagicMock()
        process.poll.return_value = returncode
        process.returncode = returncode
        return {
            "process": process,
            "path": "/x/launch-cam.mp4",
            "paths": ["/x/launch-cam.mp4"],
            "base_path": "/x/launch-cam.mp4",
            "part": 1,
            "source_url": "rtsp://cam/main",
            "record": {},
            "ends_at": time.time() + ends_in,
            "camera": "cam",
        }

    def test_restarts_early_exit_as_next_part(self):
        launch_workflow._local_rtsp_recorders["k"] = self._recorder(1, 300)
        new_process = MagicMock()
        with patch.object(
            launch_workflow,
            "_start_local_rtsp_process",
            return_value=(new_process, ["ffmpeg"]),
        ) as start:
            restarted = launch_workflow.supervise_local_rtsp_recorders()
        self.assertEqual(restarted[0]["path"], "/x/launch-cam-part2.mp4")
        remaining = start.call_args.args[3]
        self.assertTrue(290 <= remaining <= 300)
        recorder = launch_workflow._local_rtsp_recorders["k"]
        self.assertIs(recorder["process"], new_process)
        self.assertEqual(
            recorder["paths"], ["/x/launch-cam.mp4", "/x/launch-cam-part2.mp4"]
        )

    def test_leaves_running_or_finished_recorders_alone(self):
        launch_workflow._local_rtsp_recorders["running"] = self._recorder(None, 300)
        launch_workflow._local_rtsp_recorders["done"] = self._recorder(0, 5)
        with patch.object(launch_workflow, "_start_local_rtsp_process") as start:
            self.assertEqual(launch_workflow.supervise_local_rtsp_recorders(), [])
        start.assert_not_called()

    def test_restarts_running_recorder_whose_file_stopped_growing(self):
        recorder = self._recorder(None, 300)
        recorder.update({"last_size": 5000, "last_growth_at": time.time() - 60})
        stalled_process = recorder["process"]
        launch_workflow._local_rtsp_recorders["k"] = recorder
        with patch.object(
            launch_workflow, "_file_size", return_value=5000
        ), patch.object(
            launch_workflow,
            "_start_local_rtsp_process",
            return_value=(MagicMock(), ["ffmpeg"]),
        ):
            restarted = launch_workflow.supervise_local_rtsp_recorders()
        stalled_process.terminate.assert_called_once()
        self.assertEqual(restarted[0]["path"], "/x/launch-cam-part2.mp4")
        self.assertIn("stalled", restarted[0]["reason"])

    def test_growing_or_recently_started_recorder_is_not_restarted(self):
        growing = self._recorder(None, 300)
        growing.update({"last_size": 5000, "last_growth_at": time.time() - 60})
        fresh = self._recorder(None, 300)
        fresh.update({"path": "/x/fresh.mp4", "started_at": time.time() - 10})
        launch_workflow._local_rtsp_recorders.update({"g": growing, "f": fresh})
        sizes = {"/x/launch-cam.mp4": 9000, "/x/fresh.mp4": 0}
        with patch.object(
            launch_workflow, "_file_size", side_effect=lambda p: sizes[p]
        ), patch.object(launch_workflow, "_start_local_rtsp_process") as start:
            self.assertEqual(launch_workflow.supervise_local_rtsp_recorders(), [])
            fresh["last_size"] = 0
            fresh["last_growth_at"] = time.time() - 10
            self.assertEqual(launch_workflow.supervise_local_rtsp_recorders(), [])
        start.assert_not_called()
        self.assertEqual(growing["last_size"], 9000)


class LocalRtspRecordingCommandTest(unittest.TestCase):
    def test_records_audio_as_aac_by_default(self):
        cmd = _local_rtsp_ffmpeg_command("rtsp://cam/main", "/x/out.mp4", {}, 60)
        self.assertIn("0:a:0?", cmd)
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertNotIn("-an", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[-1], "/x/out.mp4")
        self.assertIn("+frag_keyframe+empty_moov+default_base_moof", cmd)
        self.assertEqual(cmd[cmd.index("-timeout") + 1], "20000000")

    def test_audio_can_be_turned_off(self):
        cmd = _local_rtsp_ffmpeg_command(
            "rtsp://cam/main", "/x/out.mp4", {"audio": False}, 60
        )
        self.assertIn("-an", cmd)
        self.assertNotIn("0:a:0?", cmd)


class ReolinkScheduleToggleTest(unittest.TestCase):
    def _response(self, payload):
        response = MagicMock()
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        return response

    def test_start_turns_on_timing_row_and_keeps_motion_rows(self):
        current = [
            {
                "cmd": "GetRecV20",
                "code": 0,
                "value": {
                    "Rec": {
                        "enable": 1,
                        "overwrite": 1,
                        "schedule": {
                            "channel": 0,
                            "table": {"MD": "1" * 168, "TIMING": "0" * 168},
                        },
                    }
                },
            }
        ]
        ok = [{"cmd": "SetRecV20", "code": 0, "value": {"rspCode": 200}}]
        context = {"host": "cam", "username": "u", "password": "p"}
        record = {"vendor": "reolink", "record_method": "schedule"}
        window = {}
        for kind, expected in (("record_start", "1"), ("record_stop", "0")):
            with patch.object(
                launch_workflow.requests,
                "request",
                side_effect=[self._response(current), self._response(ok)],
            ) as request:
                result = launch_workflow._execute_reolink_record_action(
                    {}, {"kind": kind}, record, context, window, dry_run=False
                )
            sent = request.call_args_list[1].kwargs["json"][0]["param"]["Rec"]
            self.assertEqual(sent["schedule"]["table"]["TIMING"], expected * 168)
            self.assertEqual(sent["schedule"]["table"]["MD"], "1" * 168)
            self.assertFalse(request.call_args_list[1].kwargs["verify"])
            self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
