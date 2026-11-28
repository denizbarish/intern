"""Tamper detection for the state that grants trust: ``integrity.json`` in the global store.

Every command that grants trust or changes what is enforced (approve, approve-rule, reject,
disable-rule, trust, rm) records a summary of the result: each active rule's id and the sha256 of its
file, the sha256 of ``trusted_projects.json``, and the lessons a person approved. The guard and recall
compare the live state with it:

- an active rule set or rule file that differs: the guard asks before every Bash, shell and file edit
  call ("intern state changed outside intern; run `intern doctor`"), and recall shows only lessons a
  person approved or that came from a verified correction;
- a trust list that differs (or exists with no summary at all): project stores are not recalled.

Be clear about what this is. The agent runs as the same OS user and could rewrite this file as well as
the state it describes, so it only catches ordinary or accidental edits. What stops a determined agent is
the guard's built-in rules (no writes to ``~/.intern`` from tool calls) and, above all, the Claude Code
permission and sandbox settings that ``intern doctor`` checks.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

NAME = "integrity.json"
TRUST = "trusted_projects.json"


def _sha(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def load(home: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads((home / NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def record(home: Path, approved: Iterable[str] = ()) -> Dict[str, Any]:
    """Write the summary of the current state; ``approved`` adds lesson ids a person approved."""
    from .fsutil import write_json
    from .rules import RuleBook

    old = load(home) or {}
    book = RuleBook(home)
    data = {"rules": {rule.id: rule.sha for rule in book.all() if rule.status == "active"},
            "trust": _sha(home / TRUST),
            "approved": sorted(set(old.get("approved") or []) | set(approved))}
    write_json(home / NAME, data)
    book.refresh_cache()  # keep the cache's view and the summary from the same read
    return data


def rules_ok(home: Path, active_sha: Dict[str, str]) -> bool:
    """The active rules (id -> sha256, from rules.cache) are the ones last recorded."""
    data = load(home)
    expected = (data or {}).get("rules") or {}
    return isinstance(expected, dict) and dict(expected) == dict(active_sha)


def trust_ok(home: Path) -> bool:
    data = load(home)
    current = _sha(home / TRUST)
    if data is None:
        return current is None
    return data.get("trust") == current


def approved(home: Path) -> set:
    return set((load(home) or {}).get("approved") or [])
