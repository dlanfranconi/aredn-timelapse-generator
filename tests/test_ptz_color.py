import threading
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fenetre import fenetre, ptz_color
from fenetre.ptz import PTZError, _onvif_camera, set_ir_cut_filter
from fenetre.ptz_color import ColorKeeper, in_color_hours

TZ = ZoneInfo("America/Los_Angeles")


def at(hour, minute=0, second=0):
    return datetime(2026, 12, 16, hour, minute, second, tzinfo=TZ)


def camera(**extra):
    # Sunrise 07:02 and sunset 16:52 on the test day.
    return {
        "lat": 34.73068,
        "lon": -120.43473,
        "ptz": {
            "enabled": True,
            "host": "cam",
            "color_hours": {"before_sunrise_min": 60, "after_sunset_min": 60},
        },
        **extra,
    }


class ColorHoursTest(unittest.TestCase):
    def test_color_from_before_sunrise_to_after_sunset(self):
        for moment, expected in (
            (at(5, 55), False),
            (at(6, 10), True),
            (at(12), True),
            (at(17, 45), True),
            (at(18), False),
        ):
            with self.subTest(moment=moment):
                self.assertIs(in_color_hours(camera(), moment), expected)
                # Same moments when global.timezone isn't the camera's own and
                # the sunset falls on the next calendar day.
                for zone in ("UTC", "Asia/Tokyo"):
                    moved = moment.astimezone(ZoneInfo(zone))
                    self.assertIs(in_color_hours(camera(), moved), expected)


class ColorKeeperTest(unittest.TestCase):
    def setUp(self):
        self.setter = MagicMock()
        self.keeper = ColorKeeper()

    def tick(self, cameras, moment, busy=()):
        self.setter.reset_mock()
        self.keeper.tick(cameras, set(busy), self.setter, moment)
        return [call.args[1] for call in self.setter.call_args_list]

    def test_night_launch_switches_to_color_and_back_once(self):
        cams = {"ptz": camera()}
        self.assertEqual(self.tick(cams, at(22)), ["AUTO"])
        self.assertEqual(self.tick(cams, at(22, 1)), [])
        self.assertEqual(self.tick(cams, at(22, 16), busy=["ptz"]), ["ON"])
        self.assertEqual(self.tick(cams, at(22, 25)), ["AUTO"])

    def test_day_launch_end_keeps_color(self):
        cams = {"ptz": camera()}
        self.assertEqual(self.tick(cams, at(12), busy=["ptz"]), ["ON"])
        self.assertEqual(self.tick(cams, at(12, 10)), ["ON"])

    def test_resends_color_every_minute_because_the_camera_switches_itself(self):
        cams = {"ptz": camera()}
        self.tick(cams, at(17, 20))
        self.assertEqual(self.tick(cams, at(17, 20, 30)), [])
        self.assertEqual(self.tick(cams, at(17, 21)), ["ON"])

    def test_resends_auto_hourly_in_case_the_camera_rebooted(self):
        cams = {"ptz": camera()}
        self.tick(cams, at(22))
        self.assertEqual(self.tick(cams, at(22, 59)), [])
        self.assertEqual(self.tick(cams, at(23)), ["AUTO"])

    def test_only_opted_in_active_ptz_cameras(self):
        fixed = {"lat": 34.7, "lon": -120.4}
        no_opt_in = camera()
        del no_opt_in["ptz"]["color_hours"]
        ptz_off = camera()
        ptz_off["ptz"]["enabled"] = False
        cams = {
            "fixed": fixed,
            "no_opt_in": no_opt_in,
            "ptz_off": ptz_off,
            "disabled": camera(disabled=True),
            "maintenance": camera(maintenance=True),
        }
        self.assertEqual(self.tick(cams, at(12), busy=list(cams)), [])

    def test_failure_waits_even_during_a_launch(self):
        # Retries hold the ONVIF lock that the launch's preset move needs.
        cams = {"ptz": camera()}
        failing = MagicMock(side_effect=PTZError("offline"))
        for minute, attempts in ((16, 1), (17, 1), (20, 1), (21, 2)):
            self.keeper.tick(cams, {"ptz"}, failing, at(22, minute))
            self.assertEqual(failing.call_count, attempts)

    def test_launch_cameras_go_first_and_one_failure_does_not_stop_others(self):
        order = []

        def setter(cfg, mode):
            order.append((cfg["tag"], mode))
            raise PTZError("offline")

        cams = {"a": camera(tag="a"), "b": camera(tag="b")}
        self.keeper.tick(cams, {"b"}, setter, at(22))
        self.assertEqual(order, [("b", "ON"), ("a", "AUTO")])

    def test_bad_settings_do_not_stop_other_cameras(self):
        bad = camera()
        bad["ptz"]["color_hours"] = {"before_sunrise_min": "soon"}
        self.assertEqual(self.tick({"bad": bad, "ok": camera()}, at(12)), ["ON"])


class LoopTest(unittest.TestCase):
    def test_stays_in_color_while_the_launch_is_still_recording(self):
        # The schedule can drop a launch right after liftoff.
        with patch.multiple(
            fenetre,
            cameras_config={"ptz": camera(), "other": camera()},
            global_config={"timezone": "UTC"},
            cameras_in_launch_window=lambda config: set(),
            local_rtsp_recording_active=lambda name: name == "ptz",
            interruptible_sleep=lambda seconds, event: event.set(),
        ), patch.object(fenetre, "exit_event", threading.Event()), patch.object(
            ptz_color.keeper, "tick"
        ) as tick:
            fenetre.ptz_color_loop()
        self.assertEqual(tick.call_args.args[1], {"ptz"})


class SetIrCutFilterTest(unittest.TestCase):
    def test_onvif_calls_have_a_timeout(self):
        onvif, zeep = MagicMock(), MagicMock()
        with patch.dict("sys.modules", {"onvif": onvif, "zeep": zeep}):
            _onvif_camera({"host": "cam"})
        zeep.Transport.assert_called_once_with(timeout=10, operation_timeout=10)
        self.assertIs(
            onvif.ONVIFCamera.call_args.kwargs["transport"],
            zeep.Transport.return_value,
        )

    def test_sends_only_the_filter_and_never_blocks_ptz_moves(self):
        imaging = MagicMock()
        config = camera()
        with patch(
            "fenetre.ptz._onvif_imaging_service_and_source_token",
            return_value=(imaging, "source-1"),
        ), patch("fenetre.ptz._mark_endpoint_failure") as backoff:
            set_ir_cut_filter(config, "ON")
            imaging.SetImagingSettings.assert_called_once_with(
                {
                    "VideoSourceToken": "source-1",
                    "ImagingSettings": {"IrCutFilter": "ON"},
                    "ForcePersistence": False,
                }
            )
            imaging.SetImagingSettings.side_effect = RuntimeError("boom")
            with self.assertRaises(PTZError):
                set_ir_cut_filter(config, "AUTO")
            # A backoff here would make the launch preset move fail.
            backoff.assert_not_called()


if __name__ == "__main__":
    unittest.main()
