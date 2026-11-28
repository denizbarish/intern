"""Small file helpers shared by the store and the state files."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def atomic_write(path: Path, text: str) -> None:
    """Write to a temp file in the same folder and rename: a crash never leaves half a file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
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


def write_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def append_line(path: Path, data: Any) -> None:
    """One JSON line, one ``write`` on an O_APPEND file, so parallel writers never interleave."""
    line = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
