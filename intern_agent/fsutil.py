"""Small file helpers shared by the store and the state files."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def private_dir(path: Path) -> Path:
    """``path`` as an owner-only folder (0700): created so, and tightened if it was left open."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def atomic_write(path: Path, text: str) -> None:
    """Write to a temp file in the same folder and rename: a crash never leaves half a file behind.
    Folders it creates are owner-only; existing folders keep their mode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Same scheme as tempfile.mkstemp (O_EXCL, a random name), without its import cost in every hook.
    tmp = str(path.with_name(f".tmp-{os.getpid()}-{os.urandom(4).hex()}{path.suffix}"))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_json(path: Path, default: Any) -> Any:
    """A JSON file, or ``default`` when it is missing or unreadable (state files are rebuilt, not trusted)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def max_mtime(folder: Path, suffix: str) -> float:
    """The newest mtime among ``folder`` and its ``*suffix`` files (0 when it is missing).

    A cache stamped with this value, taken before its sources were read, goes stale when any source
    changes during or after the read (a cache stamped with its own write time would hide that change)."""
    try:
        newest = folder.stat().st_mtime
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.endswith(suffix):
                    newest = max(newest, entry.stat().st_mtime)
    except OSError:
        return 0.0
    return newest


def write_stamped(path: Path, text: str, stamp: float) -> None:
    atomic_write(path, text)
    if stamp:
        os.utime(path, (stamp, stamp))


def write_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def append_line(path: Path, data: Any) -> None:
    """One JSON line, one ``write`` on an O_APPEND file, so parallel writers never interleave."""
    line = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
