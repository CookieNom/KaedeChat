"""Replica-local readiness for supervised Linux Taskiq workers."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

HEARTBEAT_SECONDS = 10
_READY = "kaede-worker-ready-"
_LIVE = "kaede-worker-live-"


def _identity(pid: int, prefix: str) -> str:
    # Field 22 is the start tick. A container restart can reuse a PID while
    # Kubernetes retains the pod's temporary volume. Ignore zombie children.
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] in {"Z", "X"}:
        raise ProcessLookupError
    return f"{prefix}{pid}-{fields[19]}"


class WorkerProbe:
    def __init__(self, *, live: bool = False) -> None:
        self.prefix = _LIVE if live else _READY
        self.marker: Path | None = None

    def update(self, ready: bool) -> None:
        if not ready:
            if self.marker is not None:
                self.marker.unlink(missing_ok=True)
                self.marker = None
            return
        if self.marker is not None:
            try:
                os.utime(self.marker, follow_symlinks=False)
                return
            except FileNotFoundError:
                self.marker = None
        fd, name = tempfile.mkstemp(prefix=_identity(os.getpid(), self.prefix) + "-")
        os.close(fd)
        self.marker = Path(name)


def ready_processes(*, live: bool = False) -> int:
    prefix = _LIVE if live else _READY
    processes: set[int] = set()
    now = time.time()
    for marker in Path(tempfile.gettempdir()).glob(f"{prefix}*"):
        try:
            pid = int(marker.name.removeprefix(prefix).split("-", 1)[0])
            if not marker.name.startswith(_identity(pid, prefix) + "-"):
                continue
            if 0 <= now - marker.lstat().st_mtime < 3 * HEARTBEAT_SECONDS:
                processes.add(pid)
        except (OSError, ValueError, IndexError):
            continue
    return len(processes)


if __name__ == "__main__":
    expected = int(sys.argv[1])
    sys.exit(
        0 if expected > 0 and ready_processes(live=sys.argv[2:] == ["--live"]) >= expected else 1
    )
