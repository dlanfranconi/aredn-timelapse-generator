import io
import logging
import unittest

from fenetre.log_sanitizer import (
    install_log_redaction,
    sanitize_bytes_for_logs,
    sanitize_text_for_logs,
)


class LogRedactionTest(unittest.TestCase):
    def setUp(self):
        install_log_redaction()
        self.stream = io.StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.logger = logging.getLogger("fenetre.test_log_redaction")
        self.logger.addHandler(self.handler)
        self.logger.propagate = False

    def tearDown(self):
        self.logger.removeHandler(self.handler)

    def test_requests_error_with_query_password(self):
        self.logger.error(
            "Failed to capture %s: %s",
            "cam",
            "HTTPSConnectionPool(host='cam', port=443): Max retries exceeded with "
            "url: /cgi-bin/api.cgi?cmd=Snap&channel=0&user=admin&password=hunter2 "
            "(Caused by NewConnectionError)",
        )
        output = self.stream.getvalue()
        self.assertNotIn("hunter2", output)
        self.assertIn("cmd=Snap", output)

    def test_traceback_is_redacted(self):
        try:
            raise RuntimeError("rtsp://admin:hunter2@10.0.0.1/x /s.cgi?chn=0&u=a&p=pw9")
        except RuntimeError:
            self.logger.exception("capture failed")
        output = self.stream.getvalue()
        self.assertIn("Traceback", output)
        self.assertNotIn("hunter2", output)
        self.assertNotIn("pw9", output)

    def test_ffmpeg_stderr(self):
        stderr = b"Input #0, rtsp, from 'rtsp://admin:hunter2@cam:554/main':\n"
        self.assertNotIn(b"hunter2", sanitize_bytes_for_logs(stderr))

    def test_plain_text_untouched(self):
        text = "Moved camera to pan 0.5, p=3 points"
        self.assertEqual(sanitize_text_for_logs(text), text)


if __name__ == "__main__":
    unittest.main()
