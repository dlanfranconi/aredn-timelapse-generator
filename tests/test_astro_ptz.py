import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fenetre import astro_ptz
from fenetre.astro_ptz import (
    AstroConfigError,
    AstroTracker,
    bearing_degrees,
    build_schedule,
    clamp_azimuth,
    clean_settings,
    day_events,
    desired_position,
    fit_calibration,
    pan_for_azimuth,
)

TZ = ZoneInfo("America/Los_Angeles")
HGE = (34.73068, -120.43473)


def full_turn_points(offset=0.0):
    # A camera whose pan -1..1 covers 360 degrees, with pan 0 facing
    # `offset` degrees.
    def pan(az):
        return ((az - offset) / 180.0 + 1) % 2 - 1

    return [{"label": str(az), "azimuth": az, "pan": pan(az)} for az in (90, 200, 300)]


def camera(**astro):
    settings = {
        "enabled": True,
        "framing": {
            "sunrise": {"tilt": 0.1, "zoom": 0.2},
            "sunset": {"tilt": 0.3, "zoom": 0.4},
        },
        "calibration": {"points": full_turn_points()},
    }
    settings.update(astro)
    return {
        "lat": HGE[0],
        "lon": HGE[1],
        "ptz": {"enabled": True, "host": "cam", "astro": settings},
    }


class GeometryTest(unittest.TestCase):
    def test_fit_handles_pan_wrapping_past_the_seam(self):
        model = fit_calibration(full_turn_points(offset=250))
        self.assertTrue(model["valid"])
        self.assertLess(model["rms_degrees"], 0.01)
        for az in (0, 45, 250, 359):
            expected = ((az - 250) / 180.0 + 1) % 2 - 1
            got = pan_for_azimuth(model, az)
            self.assertAlmostEqual(((got - expected + 1) % 2) - 1, 0, places=6)

    def test_fit_with_points_more_than_half_a_turn_apart(self):
        def pan(az):
            return ((az - 70) / 180.0 + 1) % 2 - 1

        for bearings in ((55.2, 289.4), (55.2, 289.4, 330.0), (10, 200)):
            points = [{"azimuth": az, "pan": pan(az)} for az in bearings]
            model = fit_calibration(points)
            self.assertLess(model["rms_degrees"], 0.01, bearings)
            got = pan_for_azimuth(model, 150)
            self.assertAlmostEqual(((got - pan(150) + 1) % 2) - 1, 0, places=6)

    def test_reversed_camera(self):
        points = [
            {"azimuth": az, "pan": -(az / 180.0) % 2 - 1} for az in (20, 140, 260)
        ]
        model = fit_calibration(points)
        self.assertLess(model["slope"], 0)
        self.assertLess(model["rms_degrees"], 0.01)

    def test_fit_needs_two_distinct_points(self):
        with self.assertRaises(AstroConfigError):
            fit_calibration([{"azimuth": 10, "pan": 0}])
        with self.assertRaises(AstroConfigError):
            fit_calibration([{"azimuth": 10, "pan": 0}, {"azimuth": 10, "pan": 0.2}])

    def test_bad_points_flag_a_large_error(self):
        points = full_turn_points()
        points[1]["pan"] += 0.2  # 36 degrees off
        model = fit_calibration(points)
        self.assertFalse(model["valid"])

    def test_bearing(self):
        self.assertAlmostEqual(bearing_degrees(34, -120, 35, -120), 0, places=3)
        self.assertAlmostEqual(bearing_degrees(34, -120, 34, -119), 90, delta=0.5)
        self.assertAlmostEqual(bearing_degrees(34, -120, 33, -120), 180, places=3)

    def test_clamp_including_arcs_across_north(self):
        self.assertEqual(clamp_azimuth(250, 200, 330), (250, False))
        self.assertEqual(clamp_azimuth(150, 200, 330), (200, True))
        self.assertEqual(clamp_azimuth(350, 200, 330), (330, True))
        self.assertEqual(clamp_azimuth(10, 300, 60), (10, False))
        self.assertEqual(clamp_azimuth(100, 300, 60), (60, True))
        self.assertEqual(clamp_azimuth(123, None, None), (123, False))


class AstronomyTest(unittest.TestCase):
    def test_known_day_at_hge(self):
        events = day_events(*HGE, datetime(2026, 12, 3).date(), TZ)
        self.assertAlmostEqual(events["sunrise_azimuth"], 116.7, delta=1)
        self.assertAlmostEqual(events["sunset_azimuth"], 243.2, delta=1)
        self.assertEqual(events["sunrise"].hour, 6)
        self.assertEqual(events["sunset"].hour, 16)
        # astral's moon azimuth ignores timezone offsets; a local-time call
        # put this moonrise in the northwest (321 degrees).
        self.assertEqual(events["moonrise"].hour, 1)
        self.assertTrue(60 <= events["moonrise_azimuth"] <= 130)

    def test_schedule_is_continuous_and_follows_the_sun_clockwise(self):
        now = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)
        schedule = build_schedule(*HGE, TZ, now)
        segments = schedule["segments"]
        for first, second in zip(segments, segments[1:]):
            self.assertEqual(first.end, second.start)
        day = next(
            s for s in segments if s.start_kind == "sunrise" and s.end_kind == "sunset"
        )
        self.assertGreater(day.delta, 0)  # east -> south -> west
        self.assertAlmostEqual(day.delta, 243.2 - 116.7, delta=2)
        self.assertTrue(any(m["included"] for m in schedule["moonrises"]))

    def test_desired_position_through_the_day(self):
        cam = camera()
        noon = desired_position(cam, datetime(2026, 12, 3, 12, 0, tzinfo=TZ), TZ)
        self.assertTrue(150 < noon["azimuth"] < 210)
        self.assertEqual(noon["segment"]["type"], "transition")
        hold = desired_position(cam, datetime(2026, 12, 3, 16, 40, tzinfo=TZ), TZ)
        self.assertEqual(hold["segment"]["type"], "capture")
        self.assertAlmostEqual(hold["azimuth"], 243.2, delta=1)
        self.assertEqual((hold["tilt"], hold["zoom"]), (0.3, 0.4))
        self.assertAlmostEqual(
            hold["pan"], pan_for_azimuth(fit_calibration(full_turn_points()), 243.2), 2
        )

    def test_bearing_limits_hold_the_camera(self):
        cam = camera(azimuth_min=200, azimuth_max=330)
        noon = desired_position(cam, datetime(2026, 12, 3, 12, 0, tzinfo=TZ), TZ)
        self.assertTrue(noon["clamped"])
        self.assertEqual(noon["azimuth"], 200)

    def test_moonrise_hold(self):
        cam = camera(
            framing={
                "sunrise": {"tilt": 0.1, "zoom": 0.2},
                "sunset": {"tilt": 0.3, "zoom": 0.4},
                "moonrise": {"tilt": 0.5, "zoom": 0.6},
            }
        )
        at = datetime(2026, 12, 3, 1, 55, tzinfo=TZ)
        target = desired_position(cam, at, TZ)
        self.assertEqual(target["segment"]["name"], "moonrise-hold")
        self.assertEqual((target["tilt"], target["zoom"]), (0.5, 0.6))
        off = desired_position(camera(moonrise=False), at, TZ)
        self.assertNotEqual(off["segment"]["name"], "moonrise-hold")


class TrackerTest(unittest.TestCase):
    NOW = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)

    def setUp(self):
        self.moves = []
        self.tours = []
        self.tracker = AstroTracker()

    def mover(self, name, cfg, pan, tilt, zoom):
        self.moves.append((name, round(pan, 4), tilt, zoom))

    def tick(self, cams, **kw):
        return self.tracker.tick(
            cams,
            TZ,
            self.mover,
            stop_tour=lambda name, cfg: self.tours.append(name),
            now=kw.pop("now", self.NOW),
            **kw,
        )

    def test_moves_then_waits_for_the_interval(self):
        result = self.tick({"c": camera()})
        self.assertTrue(result["c"]["moved"])
        self.assertEqual(len(self.moves), 1)
        result = self.tick({"c": camera()}, now=self.NOW + timedelta(minutes=1))
        self.assertEqual(result["c"]["reason"], "not due")
        self.assertEqual(self.tracker.status("c")["state"], "tracking")

    def test_steps_aside(self):
        cams = {"c": camera()}
        self.assertEqual(
            self.tick(cams, busy_cameras={"c"})["c"]["reason"], "launch in progress"
        )
        self.assertIn(
            "manual control",
            self.tick(cams, seconds_since_manual=lambda n: 60)["c"]["reason"],
        )
        self.assertEqual(
            self.tick(cams, is_locked=lambda n: True)["c"]["reason"], "PTZ locked"
        )
        cams["c"]["maintenance"] = True
        self.assertIn("maintenance", self.tick(cams)["c"]["reason"])
        self.assertEqual(self.moves, [])
        # After the manual hold it moves again.
        cams["c"]["maintenance"] = False
        self.assertTrue(
            self.tick(cams, seconds_since_manual=lambda n: 4000)["c"]["moved"]
        )

    def test_disabled_cameras_are_ignored(self):
        self.assertEqual(self.tick({"c": camera(enabled=False)}), {})

    def test_stops_tour_once(self):
        cam = camera()
        cam["ptz"]["tour"] = {"enabled": True}
        self.tick({"c": cam})
        self.tracker.forget_move("c")
        self.tick({"c": cam}, now=self.NOW + timedelta(minutes=10))
        self.assertEqual(self.tours, ["c"])
        self.assertEqual(len(self.moves), 2)

    def test_skips_tiny_moves(self):
        cam = camera()
        hold = datetime(2026, 12, 3, 16, 30, tzinfo=TZ)
        self.tick({"c": cam}, now=hold)
        self.tracker._state["c"]["last_move_at"] -= 600
        result = self.tick({"c": cam}, now=hold + timedelta(minutes=10))
        self.assertEqual(result["c"]["reason"], "already in position")
        self.assertEqual(len(self.moves), 1)

    def test_move_failure_is_reported_and_retried_next_interval(self):
        def broken(*args):
            raise RuntimeError("camera offline")

        result = self.tracker.tick({"c": camera()}, TZ, broken, now=self.NOW)
        self.assertIn("camera offline", result["c"]["reason"])
        self.assertEqual(self.tracker.status("c")["state"], "move failed")

    def test_unconfigured_camera_reports_why(self):
        cam = camera(calibration={"points": []})
        result = self.tick({"c": cam})
        self.assertIn("two calibration points", result["c"]["reason"])
        self.assertEqual(self.tracker.status("c")["state"], "not set up")


class SettingsTest(unittest.TestCase):
    def test_clean_settings(self):
        cleaned = clean_settings(
            {
                "enabled": True,
                "move_interval_s": "300",
                "azimuth_min": 200,
                "azimuth_max": 330,
                "framing": {
                    "sunrise": {"tilt": "0.1", "zoom": 0},
                    "sunset": {"tilt": 0.2, "zoom": 0.5},
                    "moonrise": {"tilt": None, "zoom": None},
                },
                "calibration": {"points": full_turn_points()},
            }
        )
        self.assertEqual(cleaned["move_interval_s"], 300)
        self.assertEqual(cleaned["framing"]["sunrise"], {"tilt": 0.1, "zoom": 0.0})
        self.assertNotIn("moonrise", cleaned["framing"])
        self.assertEqual(len(cleaned["calibration"]["points"]), 3)

    def test_enabling_needs_calibration_and_framing(self):
        with self.assertRaises(AstroConfigError):
            clean_settings({"enabled": True, "calibration": {"points": []}})
        with self.assertRaises(AstroConfigError):
            clean_settings(
                {"enabled": True, "calibration": {"points": full_turn_points()}}
            )
        # Off can be saved half-finished.
        self.assertFalse(clean_settings({"enabled": False})["enabled"])

    def test_rejects_out_of_range_values(self):
        for bad in (
            {"move_interval_s": 5},
            {"azimuth_min": 10},
            {"framing": {"sunset": {"tilt": 2, "zoom": 0}}},
            {"calibration": {"points": [{"azimuth": 10, "pan": 3}]}},
        ):
            with self.assertRaises(AstroConfigError, msg=bad):
                clean_settings(bad)


class LaunchWindowTest(unittest.TestCase):
    def test_cameras_in_launch_window(self):
        from fenetre.launch_workflow import cameras_in_launch_window

        launch = datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc)
        config = {
            "global": {
                "launch_workflow": {
                    "enabled": True,
                    "schedule_events": [
                        {
                            "id": "f9",
                            "name": "F9",
                            "net": launch.isoformat(),
                            "pad": {"location": {"name": "Vandenberg SFB"}},
                        }
                    ],
                    "plans": {
                        "v": {
                            "match": {"locations": ["Vandenberg"]},
                            "pre_seconds": 60,
                            "post_seconds": 180,
                            "cameras": {"ptz1": {"preset": "1"}},
                        }
                    },
                }
            },
            "cameras": {"ptz1": {}, "other": {}},
        }
        at = lambda minutes: launch + timedelta(minutes=minutes)
        self.assertEqual(cameras_in_launch_window(config, at(-10)), set())
        self.assertEqual(cameras_in_launch_window(config, at(-2.5)), {"ptz1"})
        self.assertEqual(cameras_in_launch_window(config, at(2)), {"ptz1"})
        self.assertEqual(cameras_in_launch_window(config, at(4.5)), {"ptz1"})
        self.assertEqual(cameras_in_launch_window(config, at(10)), set())
        # Downloading the recording later doesn't need the camera's view.
        plan = config["global"]["launch_workflow"]["plans"]["v"]
        plan["cameras"]["ptz1"]["record"] = {
            "download_url": "http://cam/clip",
            "download_delay_seconds": 420,
        }
        self.assertEqual(cameras_in_launch_window(config, at(10)), set())


if __name__ == "__main__":
    unittest.main()
