import os
import tempfile
import threading
import time
import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image

import fenetre.fenetre as fenetre_module
from fenetre.config import DEFAULT_MAX_CONCURRENT_IMAGE_JOBS
from fenetre.fenetre import (
    compare_ssim_references,
    configure_image_job_slots,
    get_ssim_for_area,
    image_job_slot,
    ssim_reference,
)


def _jpeg(color, size=(320, 240)):
    buf = BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG")
    return buf.getvalue()


class SsimReferenceTest(unittest.TestCase):
    def test_reference_with_area_is_small(self):
        image = Image.new("RGB", (3840, 2160), color="gray")
        size, pixels = ssim_reference(image, "0,0,1,0.35")
        self.assertEqual(size, (3840, 2160))
        self.assertEqual(pixels.shape, (50, 50))

    def test_compare_matches_get_ssim_for_area(self):
        a = Image.new("RGB", (640, 480), color="black")
        b = Image.new("RGB", (640, 480), color="white")
        b.paste((0, 0, 0), (0, 0, 320, 480))
        area = "0,0,1,1"
        self.assertAlmostEqual(
            compare_ssim_references(ssim_reference(a, area), ssim_reference(b, area)),
            get_ssim_for_area(a, b, area),
        )

    def test_invalid_area_or_size_mismatch_is_one(self):
        a = Image.new("RGB", (640, 480))
        self.assertIsNone(ssim_reference(a, "0.5,0.5,0.1,0.1"))
        self.assertEqual(compare_ssim_references(None, ssim_reference(a, None)), 1.0)
        b = Image.new("RGB", (320, 240))
        self.assertEqual(
            compare_ssim_references(ssim_reference(a, None), ssim_reference(b, None)),
            1.0,
        )


class ImageJobSlotTest(unittest.TestCase):
    def tearDown(self):
        configure_image_job_slots({})

    def test_limits_concurrency(self):
        configure_image_job_slots({"max_concurrent_image_jobs": 2})
        active = 0
        peak = 0
        lock = threading.Lock()

        def work():
            nonlocal active, peak
            with image_job_slot():
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                with lock:
                    active -= 1

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak, 2)

    def test_default_size(self):
        configure_image_job_slots({})
        self.assertEqual(
            fenetre_module._image_job_slots_size, DEFAULT_MAX_CONCURRENT_IMAGE_JOBS
        )


class _StopSnapLoop(Exception):
    pass


class SnapLoopTest(unittest.TestCase):
    """Drive the real snap loop for a few captures with a fake URL camera."""

    def test_snap_writes_each_capture_and_drops_full_frames(self):
        captures = [_jpeg(c) for c in ("black", "white", "black", "white")]
        calls = {"capture": 0, "wait": 0}
        camera_config = {
            "url": "http://camera.invalid/snap.jpg",
            "snap_interval_s": 60,
            "activity_interval_s": 10,
            "ssim_area": "0,0,1,0.5",
            "ssim_setpoint": 0.9,
            "gather_metrics": False,
        }

        # Only the thread running this test may use the fakes. Other tests can
        # leave snap threads running in the same process; without this guard
        # they would pick up these fast fakes and loop without end.
        owner = threading.get_ident()

        def _only_owner():
            if threading.get_ident() != owner:
                raise RuntimeError("fake used outside the SnapLoopTest thread")

        def fake_get_pic_from_url(*args, **kwargs):
            _only_owner()
            data = captures[calls["capture"] % len(captures)]
            calls["capture"] += 1
            return Image.open(BytesIO(data))

        def fake_wait(camera_name, interval):
            _only_owner()
            calls["wait"] += 1
            if calls["wait"] >= 3:
                # Stop via our own exception rather than the shared exit_event,
                # which other tests' leftover threads may clear.
                raise _StopSnapLoop()
            return False

        names = iter(f"2026-01-01T00-00-{i:02d}PST.jpg" for i in range(20))

        with tempfile.TemporaryDirectory() as work_dir:
            day_dir = os.path.join(work_dir, "photos", "cam", "2026-01-01")

            def fake_dir_and_name(camera_name):
                _only_owner()
                return day_dir, next(names)

            with patch.object(
                fenetre_module,
                "global_config",
                {"work_dir": work_dir, "timezone": "UTC"},
                create=True,
            ), patch.object(
                fenetre_module, "cameras_config", {"cam": camera_config}, create=True
            ), patch.object(
                fenetre_module, "sleep_intervals", {}, create=True
            ), patch.object(
                fenetre_module, "mqtt_manager", None, create=True
            ), patch.object(
                fenetre_module, "get_pic_from_url", fake_get_pic_from_url
            ), patch.object(
                fenetre_module, "wait_for_next_capture_interval", fake_wait
            ), patch.object(
                fenetre_module, "get_pic_dir_and_filename", fake_dir_and_name
            ), patch.object(
                fenetre_module, "is_sunrise_or_sunset", return_value=False
            ), patch.object(
                fenetre_module,
                "write_pic_to_disk",
                wraps=fenetre_module.write_pic_to_disk,
            ) as write_spy:
                with self.assertRaises(_StopSnapLoop):
                    fenetre_module.snap("cam", camera_config)

            written = [c.args[0] for c in write_spy.call_args_list]
            self.assertEqual(len(written), 3)
            self.assertTrue(all(p is not None for p in written))
            self.assertEqual(
                len([f for f in os.listdir(day_dir) if f.endswith(".jpg")]), 3
            )


if __name__ == "__main__":
    unittest.main()
