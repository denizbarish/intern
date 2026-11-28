"""``tools.cache``: the tool names a store's lessons are scoped to.

PreToolUse fires on every tool call. Most calls use a tool no lesson mentions, so the hook first reads
this small file and exits before importing anything heavy. The cache is rewritten whenever the store
saves or removes a lesson, and it is only trusted while it is newer than every lesson file, so a lesson
edited by hand sends the hook down the full path once, and that path writes the cache again.

This module imports only the standard library pieces a hook needs anyway.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Optional, Set

from .fsutil import write_stamped

NAME = "tools.cache"


def write(home: Path, tools: Iterable[str], stamp: float = 0.0) -> None:
    """``stamp``: the newest lesson mtime seen before the lessons were read (fsutil.max_mtime)."""
    names = sorted({str(t).split(":", 1)[0].strip() for t in tools if str(t).strip()})
    write_stamped(home / NAME, json.dumps(names), stamp)


def read(home: Path) -> Optional[Set[str]]:
    """The cached tool names, or None when the cache is missing, broken or older than a lesson file."""
    try:
        stamp = (home / NAME).stat().st_mtime
        lessons = home / "lessons"
        if lessons.exists():
            if lessons.stat().st_mtime > stamp:
                return None
            with os.scandir(lessons) as entries:
                for entry in entries:
                    if entry.name.endswith(".md") and entry.stat().st_mtime > stamp:
                        return None
        data = json.loads((home / NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {str(item) for item in data} if isinstance(data, list) else None
