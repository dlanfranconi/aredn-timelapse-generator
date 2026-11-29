import os
import tempfile
import unittest

import fenetre.fenetre as fenetre_module
from fenetre.fenetre import cached_camera_timelapses, discover_camera_timelapses


def _touch(path, content=b"video"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


class TimelapseListingTest(unittest.TestCase):
    def setUp(self):
        fenetre_module._timelapse_list_cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.work_dir = self.tmp.name
        self.cam_dir = os.path.join(self.work_dir, "photos", "cam")

    def tearDown(self):
        fenetre_module._timelapse_list_cache.clear()
        self.tmp.cleanup()

    def test_ignores_photos_and_empty_or_misnamed_videos(self):
        day = os.path.join(self.cam_dir, "2026-11-20")
        _touch(os.path.join(day, "2026-11-20.mp4"))
        _touch(os.path.join(day, "2026-11-20.webm"))
        _touch(os.path.join(day, "2026-11-20T10-00-00UTC.jpg"))
        _touch(os.path.join(day, "other.mp4"))
        _touch(os.path.join(self.cam_dir, "2026-11-21", "2026-11-21.mp4"), b"")
        os.makedirs(os.path.join(self.cam_dir, "2026-11-22", "2026-11-22.mp4"))

        items = discover_camera_timelapses("cam", self.work_dir, {}, {})
        self.assertEqual(
            [(i["date"], i["format"]) for i in items], [("2026-11-20", "mp4")]
        )
        self.assertEqual(items[0]["bytes"], 5)

    def test_cache_reused_until_new_day_folder(self):
        _touch(os.path.join(self.cam_dir, "2026-11-20", "2026-11-20.mp4"))
        first = cached_camera_timelapses("cam", self.work_dir, {}, {})
        self.assertEqual(len(first), 1)

        # A new file in an existing day is served from cache...
        _touch(os.path.join(self.cam_dir, "2026-11-20", "2026-11-20.webm"))
        self.assertIs(cached_camera_timelapses("cam", self.work_dir, {}, {}), first)

        # ...but a new day folder changes the camera folder and refreshes it.
        _touch(os.path.join(self.cam_dir, "2026-11-21", "2026-11-21.mp4"))
        st = os.stat(self.cam_dir)
        os.utime(self.cam_dir, (st.st_atime, st.st_mtime + 5))
        dates = [
            i["date"] for i in cached_camera_timelapses("cam", self.work_dir, {}, {})
        ]
        self.assertEqual(dates, ["2026-11-21", "2026-11-20"])


if __name__ == "__main__":
    unittest.main()
