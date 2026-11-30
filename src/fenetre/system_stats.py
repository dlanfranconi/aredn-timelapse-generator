"""CPU and memory figures for the admin dashboard's System panel.

Reads cgroup v2 (the container's own limits and usage) and /proc directly so
no extra dependency is needed. Every reader degrades to None when a file is
missing (cgroup v1 hosts, non-Linux dev machines).
"""

import os
import threading
import time
from typing import Dict, List, Optional

CGROUP_ROOT = "/sys/fs/cgroup"
PROC_ROOT = "/proc"
TOP_PROCESS_COUNT = 8

_CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r") as f:
            return f.read()
    except OSError:
        return None


def _read_int(path: str) -> Optional[int]:
    text = _read(path)
    if text is None:
        return None
    text = text.strip()
    if text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _read_keyed(path: str) -> Dict[str, int]:
    values = {}
    for line in (_read(path) or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                values[parts[0].rstrip(":")] = int(parts[1])
            except ValueError:
                pass
    return values


def cgroup_cpu_limit_cores(root: str = CGROUP_ROOT) -> Optional[float]:
    text = _read(os.path.join(root, "cpu.max"))
    if not text:
        return None
    parts = text.split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        return int(parts[0]) / int(parts[1])
    except (ValueError, ZeroDivisionError):
        return None


def read_cgroup_memory(root: str = CGROUP_ROOT) -> Optional[Dict]:
    current = _read_int(os.path.join(root, "memory.current"))
    if current is None:
        return None
    stat = _read_keyed(os.path.join(root, "memory.stat"))
    # Same "used" figure as `docker stats`: page cache that can be dropped
    # (inactive_file) doesn't count.
    used = max(0, current - stat.get("inactive_file", 0))
    return {
        "used_bytes": used,
        "limit_bytes": _read_int(os.path.join(root, "memory.max")),
        "anon_bytes": stat.get("anon"),
        "file_cache_bytes": stat.get("file"),
        "swap_bytes": _read_int(os.path.join(root, "memory.swap.current")),
        "oom_kills": _read_keyed(os.path.join(root, "memory.events")).get("oom_kill"),
    }


def read_host_memory(proc_root: str = PROC_ROOT) -> Optional[Dict]:
    info = _read_keyed(os.path.join(proc_root, "meminfo"))
    if "MemTotal" not in info:
        return None
    kib = 1024
    return {
        "total_bytes": info["MemTotal"] * kib,
        "available_bytes": info.get("MemAvailable", 0) * kib,
        "swap_total_bytes": info.get("SwapTotal", 0) * kib,
        "swap_free_bytes": info.get("SwapFree", 0) * kib,
    }


def read_load_average(proc_root: str = PROC_ROOT) -> Optional[List[float]]:
    text = _read(os.path.join(proc_root, "loadavg"))
    if not text:
        return None
    try:
        return [float(value) for value in text.split()[:3]]
    except ValueError:
        return None


def _own_cgroup(proc_root: str, pid: str) -> Optional[str]:
    return _read(os.path.join(proc_root, pid, "cgroup"))


def _process_samples(proc_root: str = PROC_ROOT) -> Dict[int, Dict]:
    """CPU ticks and RSS for processes in this process's cgroup.

    In Docker that is the whole container (fenetre, go2rtc, ffmpeg); on a bare
    install it is fenetre's service, not every process on the host.
    """
    mine = _own_cgroup(proc_root, "self")
    samples = {}
    try:
        pids = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return samples
    for pid in pids:
        if mine is not None and _own_cgroup(proc_root, pid) != mine:
            continue
        stat_text = _read(os.path.join(proc_root, pid, "stat"))
        if not stat_text:
            continue
        # comm is in parentheses and may contain spaces.
        close = stat_text.rfind(")")
        name = stat_text[stat_text.find("(") + 1 : close]
        fields = stat_text[close + 2 :].split()
        try:
            ppid = int(fields[1])
            ticks = int(fields[11]) + int(fields[12])
            rss = int(fields[21]) * _PAGE_SIZE
        except (IndexError, ValueError):
            continue
        cmdline = ""
        if name == "ffmpeg":
            raw = _read(os.path.join(proc_root, pid, "cmdline")) or ""
            cmdline = raw.replace("\0", " ")
        samples[int(pid)] = {
            "name": name,
            "ppid": ppid,
            "cmdline": cmdline,
            "ticks": ticks,
            "rss_bytes": rss,
        }
    for proc in samples.values():
        proc["role"] = _process_role(proc, samples)
    return samples


def _process_role(proc: Dict, samples: Dict[int, Dict]) -> Optional[str]:
    """What an ffmpeg process is for, so live-view streams aren't counted
    as timelapse encodes."""
    if proc["name"] != "ffmpeg":
        return None
    parent = samples.get(proc["ppid"])
    if parent and parent["name"] == "go2rtc":
        return "live view"
    cmdline = proc["cmdline"]
    if "-pattern_type" in cmdline or " concat " in f" {cmdline} ":
        return "timelapse encode"
    if "rtsp://" in cmdline or "rtsps://" in cmdline:
        return "RTSP capture"
    return None


def own_cgroup_dir(cgroup_root: str = CGROUP_ROOT, proc_root: str = PROC_ROOT) -> str:
    """This process's cgroup v2 directory.

    Inside Docker (private cgroup namespace) that is the mount root, i.e. the
    container; on a bare install it is fenetre's own service/scope rather
    than the whole machine.
    """
    for line in (_own_cgroup(proc_root, "self") or "").splitlines():
        if line.startswith("0::"):
            relative = line[3:].strip().lstrip("/")
            candidate = os.path.join(cgroup_root, relative)
            if os.path.isdir(candidate):
                return candidate
    return cgroup_root


class SystemSampler:
    """Turns cumulative CPU counters into percentages between calls."""

    def __init__(self, cgroup_root: Optional[str] = None, proc_root: str = PROC_ROOT):
        self.cgroup_root = cgroup_root or own_cgroup_dir(proc_root=proc_root)
        self.proc_root = proc_root
        self._lock = threading.Lock()
        self._last = None

    def _snapshot(self) -> Dict:
        cpu_stat = _read_keyed(os.path.join(self.cgroup_root, "cpu.stat"))
        return {
            "time": time.monotonic(),
            "cgroup_usage_usec": cpu_stat.get("usage_usec"),
            "processes": _process_samples(self.proc_root),
        }

    def sample(self) -> Dict:
        with self._lock:
            previous = self._last
            if previous is None or time.monotonic() - previous["time"] > 60:
                # No recent baseline: take a short one so the first reading
                # isn't a lifetime average.
                previous = self._snapshot()
                time.sleep(0.3)
            current = self._snapshot()
            self._last = current

        elapsed = max(1e-6, current["time"] - previous["time"])
        host_cores = os.cpu_count() or 1
        limit_cores = cgroup_cpu_limit_cores(self.cgroup_root)

        cpu_percent = None
        if (
            current["cgroup_usage_usec"] is not None
            and previous["cgroup_usage_usec"] is not None
        ):
            used = current["cgroup_usage_usec"] - previous["cgroup_usage_usec"]
            # 100% = one full core, like `docker stats` and top.
            cpu_percent = round(max(0.0, used / 1e6 / elapsed * 100), 1)

        processes = []
        for pid, proc in current["processes"].items():
            before = previous["processes"].get(pid)
            delta = proc["ticks"] - before["ticks"] if before else 0
            processes.append(
                {
                    "pid": pid,
                    "name": proc["name"],
                    "role": proc.get("role"),
                    "cpu_percent": round(
                        max(0.0, delta / _CLOCK_TICKS / elapsed * 100), 1
                    ),
                    "rss_bytes": proc["rss_bytes"],
                }
            )
        processes.sort(key=lambda p: (p["cpu_percent"], p["rss_bytes"]), reverse=True)
        if cpu_percent is None and processes:
            cpu_percent = round(sum(p["cpu_percent"] for p in processes), 1)

        return {
            "cpu": {
                "percent": cpu_percent,
                "host_cores": host_cores,
                "limit_cores": limit_cores,
            },
            "memory": read_cgroup_memory(self.cgroup_root),
            "host": {
                "memory": read_host_memory(self.proc_root),
                "load_average": read_load_average(self.proc_root),
            },
            "processes": processes[:TOP_PROCESS_COUNT],
            "encoders_running": sum(
                1 for p in processes if p["role"] == "timelapse encode"
            ),
            "live_view_streams": sum(1 for p in processes if p["role"] == "live view"),
        }


default_sampler = SystemSampler()
