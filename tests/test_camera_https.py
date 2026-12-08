"""Camera HTTPS requests accept self-signed certificates unless verify_ssl is set."""

import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch

from PIL import Image

from fenetre.http_auth import camera_tls_verify


def _jpeg_response():
    buffer = BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="JPEG")
    response = MagicMock()
    response.content = buffer.getvalue()
    response.headers = {"Content-Type": "image/jpeg"}
    response.raise_for_status.return_value = None
    return response


class CameraHttpsTest(unittest.TestCase):
    def test_verify_flag_parsing(self):
        self.assertFalse(camera_tls_verify(None))
        self.assertFalse(camera_tls_verify({}))
        self.assertFalse(camera_tls_verify({"verify_ssl": "no"}))
        self.assertTrue(camera_tls_verify({"verify_ssl": True}))
        self.assertTrue(camera_tls_verify({"verify_ssl": "true"}))

    def test_admin_snapshot_test_accepts_self_signed_https(self):
        from fenetre import admin_server

        with patch.object(
            admin_server.requests, "get", return_value=_jpeg_response()
        ) as get:
            admin_server._fetch_snapshot_bytes(
                "https://cam.local.mesh/cgi-bin/api.cgi?cmd=Snap",
                camera_config={},
            )
            self.assertIs(get.call_args.kwargs["verify"], False)
            admin_server._fetch_snapshot_bytes(
                "https://cam.example.org/snap.jpg",
                camera_config={"verify_ssl": True},
            )
            self.assertIs(get.call_args.kwargs["verify"], True)

    def test_image_profile_requests_accept_self_signed_https(self):
        from fenetre import image_profiles

        camera = {
            "url": "https://cam.local.mesh/cgi-bin/api.cgi?cmd=Snap",
            "image_profiles": {
                "enabled": True,
                "profiles": {
                    "day": {
                        "actions": [
                            {"method": "POST", "url": "https://cam.local.mesh/x"}
                        ]
                    }
                },
            },
        }
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.status_code = 200
        response.text = "ok"
        response.headers = {}
        with patch.object(
            image_profiles.requests, "request", return_value=response
        ) as request:
            image_profiles.apply_image_profile("cam", camera, "day", dry_run=False)
        self.assertIs(request.call_args.kwargs["verify"], False)


if __name__ == "__main__":
    unittest.main()
