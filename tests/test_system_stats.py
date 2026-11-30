import os
import tempfile
import unittest
from unittest.mock import patch

from fenetre.admin_server import app as flask_app
from fenetre.system_stats import (
    SystemSampler,
    cgroup_cpu_limit_cores,
    own_cgroup_dir,
    read_cgroup_memory,
    read_host_memory,
)


def _write(root, name, text):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class CgroupReadersTest(unittest.TestCase):
    def test_memory_excludes_inactive_file_cache(self):
        with tempfile.TemporaryDirectory() as root:
            _write(root, "memory.current", "1500\n")
            _write(root, "memory.max", "2000\n")
            _write(root, "memory.stat", "anon 900\nfile 600\ninactive_file 400\n")
            _write(root, "memory.events", "low 0\noom 1\noom_kill 2\n")
            memory = read_cgroup_memory(root)
        self.assertEqual(memory["used_bytes"], 1100)
        self.assertEqual(memory["limit_bytes"], 2000)
        self.assertEqual(memory["oom_kills"], 2)

    def test_missing_cgroup_and_unlimited_values(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(read_cgroup_memory(root))
            self.assertIsNone(cgroup_cpu_limit_cores(root))
            _write(root, "memory.current", "10\n")
            _write(root, "memory.max", "max\n")
            _write(root, "cpu.max", "max 100000\n")
            self.assertIsNone(read_cgroup_memory(root)["limit_bytes"])
            self.assertIsNone(cgroup_cpu_limit_cores(root))
            _write(root, "cpu.max", "150000 100000\n")
            self.assertEqual(cgroup_cpu_limit_cores(root), 1.5)

    def test_host_memory_and_own_cgroup(self):
        with tempfile.TemporaryDirectory() as proc, tempfile.TemporaryDirectory() as cg:
            _write(proc, "meminfo", "MemTotal: 4000 kB\nMemAvailable: 1000 kB\n")
            host = read_host_memory(proc)
            self.assertEqual(host["total_bytes"], 4000 * 1024)
            self.assertEqual(host["available_bytes"], 1000 * 1024)

            _write(proc, "self/cgroup", "0::/system.slice/fenetre.service\n")
            os.makedirs(os.path.join(cg, "system.slice", "fenetre.service"))
            self.assertEqual(
                own_cgroup_dir(cg, proc),
                os.path.join(cg, "system.slice", "fenetre.service"),
            )
            _write(proc, "self/cgroup", "0::/\n")
            self.assertEqual(own_cgroup_dir(cg, proc).rstrip("/"), cg)


class SamplerTest(unittest.TestCase):
    def test_cpu_percent_from_usage_delta(self):
        with tempfile.TemporaryDirectory() as cg, tempfile.TemporaryDirectory() as proc:
            _write(cg, "cpu.stat", "usage_usec 1000000\n")
            sampler = SystemSampler(cgroup_root=cg, proc_root=proc)
            times = iter([100.0, 100.0, 100.0, 102.0, 102.0])
            with patch("fenetre.system_stats.time.monotonic", lambda: next(times)):
                sampler.sample()  # baseline (first call takes its own short one)
                _write(cg, "cpu.stat", "usage_usec 4000000\n")
                stats = sampler.sample()
        # 3 CPU-seconds over 2 s = 150% (one core = 100%).
        self.assertEqual(stats["cpu"]["percent"], 150.0)


class ProcessRoleTest(unittest.TestCase):
    def _proc(self, proc_root, pid, ppid, name, cmdline=""):
        # comm, then state, ppid, ... utime(14) stime(15) ... rss(24)
        fields = ["S", str(ppid)] + ["0"] * 9 + ["50", "50"] + ["0"] * 8 + ["10"]
        _write(proc_root, f"{pid}/stat", f"{pid} ({name}) " + " ".join(fields))
        _write(proc_root, f"{pid}/cgroup", "0::/\n")
        _write(proc_root, f"{pid}/cmdline", cmdline.replace(" ", "\0"))

    def test_live_view_ffmpeg_is_not_an_encode(self):
        with tempfile.TemporaryDirectory() as proc, tempfile.TemporaryDirectory() as cg:
            _write(proc, "self/cgroup", "0::/\n")
            self._proc(proc, 20, 1, "go2rtc")
            self._proc(proc, 21, 1, "fenetre")
            self._proc(proc, 40, 20, "ffmpeg", "ffmpeg -i rtsp://cam/stream -c copy")
            self._proc(
                proc,
                50,
                21,
                "ffmpeg",
                "ffmpeg -framerate 30 -pattern_type glob -i /x/*.jpg out.mp4",
            )
            self._proc(proc, 60, 21, "ffmpeg", "ffmpeg -rtsp_transport tcp -i rtsp://c")
            stats = SystemSampler(cgroup_root=cg, proc_root=proc).sample()
        roles = {p["pid"]: p["role"] for p in stats["processes"]}
        self.assertEqual(roles[40], "live view")
        self.assertEqual(roles[50], "timelapse encode")
        self.assertEqual(roles[60], "RTSP capture")
        self.assertIsNone(roles[21])
        self.assertEqual(stats["encoders_running"], 1)
        self.assertEqual(stats["live_view_streams"], 1)


class SystemStatsEndpointTest(unittest.TestCase):
    def setUp(self):
        flask_app.config["FENETRE_ADMIN_AUTH_ENABLED"] = False
        self.client = flask_app.test_client()

    def tearDown(self):
        flask_app.config.pop("RUNTIME_STATS_PROVIDER", None)

    def test_includes_runtime_counters(self):
        flask_app.config["RUNTIME_STATS_PROVIDER"] = lambda: {"image_jobs_active": 1}
        response = self.client.get("/api/system/stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json["runtime"], {"image_jobs_active": 1})
        self.assertIn("cpu", response.json)

    def test_runtime_provider_failure_still_returns_stats(self):
        def broken():
            raise RuntimeError("boom")

        flask_app.config["RUNTIME_STATS_PROVIDER"] = broken
        response = self.client.get("/api/system/stats")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json["runtime"])


if __name__ == "__main__":
    unittest.main()
