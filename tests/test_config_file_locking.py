import os
import tempfile
import threading
import time
import unittest

import yaml

from fenetre import auth
from fenetre.config_file import (
    load_config_yaml,
    locked_config,
    write_config_text,
    write_locked,
)

FULL = {
    "cameras": {f"cam{i}": {"url": f"http://cam{i}/snap.jpg"} for i in range(50)},
    "global": {"work_dir": "/tmp/x", "timezone": "UTC"},
    "users": {"admin": {"role": "superadmin", "password_hash": "h"}},
}


class ConfigFileLockingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "config.yaml")
        write_config_text(self.path, yaml.safe_dump(FULL, sort_keys=False))

    def test_reader_waits_for_a_write_in_progress(self):
        text = yaml.safe_dump(FULL, sort_keys=False)
        half_written = threading.Event()

        def slow_writer():
            with locked_config(self.path, exclusive=True) as handle:
                handle.seek(0)
                handle.truncate()
                handle.write(text[: len(text) // 2])
                handle.flush()
                half_written.set()
                time.sleep(0.5)
                write_locked(handle, text)

        writer = threading.Thread(target=slow_writer)
        writer.start()
        half_written.wait(5)
        self.assertEqual(load_config_yaml(self.path), FULL)
        writer.join()

    def test_login_check_during_a_save_keeps_the_config(self):
        # The production failure: a save was rewriting the file when a login
        # check read it, saw no users, and wrote the half-file back.
        text = yaml.safe_dump(FULL, sort_keys=False)
        half_written = threading.Event()

        def slow_writer():
            with locked_config(self.path, exclusive=True) as handle:
                handle.seek(0)
                handle.truncate()
                handle.write(text[: len(text) // 3])
                handle.flush()
                half_written.set()
                time.sleep(0.5)
                write_locked(handle, text)

        writer = threading.Thread(target=slow_writer)
        writer.start()
        half_written.wait(5)
        self.assertFalse(auth.ensure_default_admin_user(self.path))
        writer.join()
        self.assertEqual(load_config_yaml(self.path), FULL)

    def test_damaged_config_gets_no_default_admin(self):
        damaged = {"cameras": FULL["cameras"]}
        write_config_text(self.path, yaml.safe_dump(damaged))
        with self.assertLogs("fenetre.auth", level="ERROR"):
            self.assertFalse(auth.ensure_default_admin_user(self.path))
        self.assertEqual(load_config_yaml(self.path), damaged)

    def test_complete_config_without_users_still_gets_default_admin(self):
        legacy = {"global": FULL["global"], "cameras": {}}
        write_config_text(self.path, yaml.safe_dump(legacy))
        self.assertTrue(auth.ensure_default_admin_user(self.path))
        saved = load_config_yaml(self.path)
        self.assertIn("admin", saved["users"])
        self.assertEqual(saved["global"], FULL["global"])

    def test_shorter_rewrite_leaves_no_trailing_bytes(self):
        write_config_text(self.path, "a: 1\n")
        self.assertEqual(load_config_yaml(self.path), {"a": 1})


if __name__ == "__main__":
    unittest.main()
