"""Cross-process, non-blocking sync lock.

Two syncs at once (cron + MCP tool, or a double click) must not both run.
`fcntl.flock` is released automatically by the OS if the process dies, so a
crashed run can never leave a stale lock behind.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path


class SyncAlreadyRunning(RuntimeError):
    pass


class SyncLock:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._fd: int | None = None

    def __enter__(self) -> "SyncLock":
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SyncAlreadyRunning("another sync is already running")
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
