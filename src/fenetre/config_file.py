"""Locked reads and writes of config.yaml.

config.yaml is usually a single-file Docker bind mount, so it can't be
replaced atomically with a rename; it's rewritten in place instead. Without
a lock, a reader that runs mid-write sees a truncated file. That happened in
production: a login check read half the file, found no users section (it's
at the end), added a default admin and saved the half-file back, wiping
everything after the cut. Writers hold an exclusive flock while rewriting;
readers hold a shared one.
"""

import os
from contextlib import contextmanager

import yaml

try:
    import fcntl
except ImportError:  # pragma: no cover - not available on Windows
    fcntl = None


@contextmanager
def locked_config(path: str, exclusive: bool = False):
    """Open the config file under a shared (or exclusive) lock.

    Exclusive opens are read/write and create the file if missing; shared
    opens are read-only and raise FileNotFoundError if it's missing. flock
    isn't reentrant across separate opens, so don't call the other helpers
    here while holding this.
    """
    if exclusive:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        handle = os.fdopen(fd, "r+")
    else:
        handle = open(path, "r")
    with handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield handle
        finally:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_UN)


def read_locked(handle) -> str:
    handle.seek(0)
    return handle.read()


def write_locked(handle, text: str) -> None:
    """Replace the contents of a file opened with locked_config(exclusive=True)."""
    handle.seek(0)
    handle.write(text)
    handle.truncate()
    handle.flush()
    os.fsync(handle.fileno())


def read_config_text(path: str) -> str:
    with locked_config(path) as handle:
        return handle.read()


def load_config_yaml(path: str):
    return yaml.safe_load(read_config_text(path)) or {}


def write_config_text(path: str, text: str) -> None:
    with locked_config(path, exclusive=True) as handle:
        write_locked(handle, text)
