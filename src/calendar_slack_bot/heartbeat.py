from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path


def write_heartbeat(path: Path, when: datetime) -> None:
    """Write the liveness timestamp atomically.

    The default path lives on tmpfs (/dev/shm), so the per-loop heartbeat never
    touches the disk. It only needs to survive as long as the container does.
    """

    if when.tzinfo is None:
        raise ValueError("heartbeat timestamps must be timezone-aware")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(when.isoformat(), encoding="utf-8")
    os.replace(tmp, path)


def read_heartbeat(path: Path) -> datetime | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
