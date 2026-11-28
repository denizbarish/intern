"""Which project stores intern may read lessons from.

A repository can carry a committed ``.intern/`` folder. Recalling its lessons would let anyone who
publishes a repository write instructions into the agent's context the moment it is cloned (memory
poisoning through the repo, spec K7 and K8). So a project store counts only when its root is listed in
the global store's ``trusted_projects.json``: intern adds a root when it creates that store itself
(``intern add --project``), and ``intern trust [path]`` adds one by hand.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

from .fsutil import write_json

NAME = "trusted_projects.json"


def _key(root: Path) -> str:
    try:
        return str(root.resolve())
    except OSError:
        return str(root)


def roots(home: Path) -> List[str]:
    try:
        data = json.loads((home / NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("roots") if isinstance(data, dict) else None
    return [str(item) for item in items] if isinstance(items, list) else []


def is_trusted(home: Path, root: Path) -> bool:
    return _key(root) in roots(home)


def add(home: Path, root: Path) -> bool:
    """Trust ``root``; False when it already was."""
    current = roots(home)
    key = _key(root)
    if key in current:
        return False
    write_json(home / NAME, {"roots": current + [key]})
    from . import integrity  # here: hooks import this module and never change trust

    integrity.record(home)
    return True
