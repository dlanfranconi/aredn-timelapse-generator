import os
import tempfile
import unittest

import yaml

from fenetre.admin_server import _build_camera_config, _merge_guided_camera_update
from fenetre.cameras_metadata import (
    build_cameras_metadata,
    camera_capture_paused,
    camera_in_maintenance,
)
from fenetre.config import config_load
from fenetre.go2rtc import build_go2rtc_runtime_config


class MaintenanceFlagsTest(unittest.TestCase):
    def test_capture_paused(self):
        self.assertFalse(camera_capture_paused({}))
        self.assertTrue(camera_capture_paused({"disabled": True}))
        self.assertTrue(camera_capture_paused({"maintenance": True}))
        self.assertFalse(camera_in_maintenance({"disabled": True}))


class MaintenanceMetadataTest(unittest.TestCase):
    def _metadata(self, cam_conf):
        global_config = {"go2rtc": {"enabled": True}}
        with tempfile.TemporaryDirectory() as tmp:
            data = build_cameras_metadata(
                {"cam": cam_conf},
                global_config,
                {},
                os.path.join(tmp, "cameras.json"),
                include_removed=False,
            )
        return data["cameras"][0]

    def test_maintenance_camera_listed_with_note_and_no_live_view(self):
        meta = self._metadata(
            {
                "url": "http://cam/snap.jpg",
                "rtsp_url": "rtsp://cam/stream",
                "maintenance": True,
                "maintenance_note": "  Back Dec 5  ",
            }
        )
        self.assertTrue(meta["maintenance"])
        self.assertEqual(meta["maintenance_note"], "Back Dec 5")
        self.assertNotIn("go2rtc", meta)
        self.assertEqual(meta["image"], os.path.join("photos", "cam", "latest.jpg"))

    def test_normal_camera_has_no_maintenance_fields(self):
        meta = self._metadata({"url": "http://cam/snap.jpg"})
        self.assertNotIn("maintenance", meta)
        self.assertNotIn("maintenance_note", meta)


class MaintenanceGo2rtcTest(unittest.TestCase):
    def test_runtime_config_skips_maintenance_cameras(self):
        runtime_config = build_go2rtc_runtime_config(
            {
                "global": {"go2rtc": {"enabled": True}},
                "cameras": {
                    "Up": {"rtsp_url": "rtsp://example.test/up"},
                    "Down": {
                        "rtsp_url": "rtsp://example.test/down",
                        "maintenance": True,
                    },
                },
            }
        )
        sources = str(runtime_config["streams"])
        self.assertIn("example.test/up", sources)
        self.assertNotIn("example.test/down", sources)


class MaintenanceConfigTest(unittest.TestCase):
    def test_fields_survive_validation(self):
        config = {
            "global": {"work_dir": "/tmp/fenetre-maint-test", "timezone": "UTC"},
            "cameras": {
                "cam": {
                    "url": "http://cam/snap.jpg",
                    "maintenance": True,
                    "maintenance_note": "Tower work",
                }
            },
        }
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(config, f)
            path = f.name
        try:
            _, cameras, _, _, _ = config_load(path)
        finally:
            os.unlink(path)
        self.assertIs(cameras["cam"]["maintenance"], True)
        self.assertEqual(cameras["cam"]["maintenance_note"], "Tower work")


class GuidedEditorTest(unittest.TestCase):
    BASE = {
        "name": "cam",
        "capture_source": "snapshot",
        "url": "http://cam/snap.jpg",
        "require_test": False,
    }

    def test_maintenance_set_and_cleared_by_guided_editor(self):
        _, camera = _build_camera_config(
            dict(self.BASE, maintenance=True, maintenance_note="Back soon")
        )
        self.assertTrue(camera["maintenance"])
        self.assertEqual(camera["maintenance_note"], "Back soon")

        existing = dict(camera)
        _, cleared = _build_camera_config(dict(self.BASE, maintenance=False), existing)
        merged = _merge_guided_camera_update(existing, cleared)
        self.assertNotIn("maintenance", merged)
        self.assertNotIn("maintenance_note", merged)

    def test_guided_edit_keeps_disabled_flag(self):
        # The guided form has no Disabled control; saving it used to drop
        # `disabled: true` from the camera.
        existing = {"url": "http://cam/snap.jpg", "disabled": True}
        _, camera = _build_camera_config(dict(self.BASE), existing)
        merged = _merge_guided_camera_update(existing, camera)
        self.assertTrue(merged["disabled"])


if __name__ == "__main__":
    unittest.main()
