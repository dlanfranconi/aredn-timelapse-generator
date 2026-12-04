import http.client
import http.server
import os
import tempfile
import threading
import unittest

from fenetre.fenetre import FenetreHTTPRequestHandler
from fenetre.launch_workflow import _camera_name_for_recording


class _Handler(FenetreHTTPRequestHandler):
    root = ""

    # Skip the public visibility checks; only the file-serving path is
    # under test here.
    do_GET = http.server.SimpleHTTPRequestHandler.do_GET

    def translate_path(self, path):
        return os.path.join(self.root, path.lstrip("/").split("?")[0])

    def log_message(self, *args):
        pass


class RangeRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = bytes(range(256)) * 40  # 10240 bytes
        os.makedirs(os.path.join(self.tmp.name, "launches"))
        with open(os.path.join(self.tmp.name, "launches", "clip.mp4"), "wb") as f:
            f.write(self.data)
        _Handler.root = self.tmp.name
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_private_work_dir_files_are_not_served(self):
        for name in ("launch_workflow_state.json", "config.yaml.bak"):
            with open(os.path.join(self.tmp.name, name), "w") as f:
                f.write("secret")
        for method in ("GET", "HEAD"):
            for path in (
                "/launch_workflow_state.json",
                "/config.yaml.bak",
                "/launches/../launch_workflow_state.json",
                "/%2e%2e/launch_workflow_state.json",
            ):
                conn = http.client.HTTPConnection(*self.server.server_address)
                conn.request(method, path)
                response = conn.getresponse()
                body = response.read()
                self.assertEqual(response.status, 404, (method, path))
                self.assertNotIn(b"secret", body)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _get(self, range_header=None):
        conn = http.client.HTTPConnection(*self.server.server_address)
        headers = {"Range": range_header} if range_header else {}
        conn.request("GET", "/launches/clip.mp4", headers=headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response, body

    def test_full_response_advertises_ranges(self):
        response, body = self._get()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Accept-Ranges"), "bytes")
        self.assertEqual(body, self.data)

    def test_open_and_closed_ranges(self):
        response, body = self._get("bytes=100-199")
        self.assertEqual(response.status, 206)
        self.assertEqual(response.getheader("Content-Range"), "bytes 100-199/10240")
        self.assertEqual(body, self.data[100:200])

        response, body = self._get("bytes=10000-")
        self.assertEqual(response.status, 206)
        self.assertEqual(body, self.data[10000:])

        response, body = self._get("bytes=-40")
        self.assertEqual(body, self.data[-40:])

    def test_range_past_end_is_416(self):
        response, _ = self._get("bytes=20000-")
        self.assertEqual(response.status, 416)
        self.assertEqual(response.getheader("Content-Range"), "bytes */10240")


class LaunchRecordingCameraNameTest(unittest.TestCase):
    cameras = {
        "k7az-cuesta-peak": "K7AZ-Cuesta-Peak",
        "k7az-cuesta-peak-ptz": "K7AZ-Cuesta-Peak-PTZ",
        "k7az-ohw-se-cam": "K7AZ-OHW-SE-CAM",
    }

    def test_suffixes_map_back_to_camera(self):
        for filename, camera in [
            ("l1-K7AZ-OHW-SE-CAM.mp4", "K7AZ-OHW-SE-CAM"),
            ("l1-K7AZ-OHW-SE-CAM-sd-02.mp4", "K7AZ-OHW-SE-CAM"),
            ("l1-K7AZ-OHW-SE-CAM-part3.mp4", "K7AZ-OHW-SE-CAM"),
            ("l1-K7AZ-Cuesta-Peak-PTZ-01.mp4", "K7AZ-Cuesta-Peak-PTZ"),
            ("l1-K7AZ-Cuesta-Peak.mp4", "K7AZ-Cuesta-Peak"),
        ]:
            self.assertEqual(
                _camera_name_for_recording("l1", filename, self.cameras), camera
            )

    def test_unknown_camera_is_not_mapped_to_a_real_one(self):
        self.assertEqual(
            _camera_name_for_recording("l1", "l1-Other-Cam.mp4", self.cameras),
            "Other-Cam",
        )


if __name__ == "__main__":
    unittest.main()
