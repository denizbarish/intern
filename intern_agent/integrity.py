"""Tamper detection for the state that grants trust: ``integrity.json`` in the global store.

Every command that grants trust or changes what is enforced (approve, approve-rule, reject,
disable-rule, trust, rm) records a summary of the result: each active rule's id and the sha256 of its
file, the sha256 of ``trusted_projects.json``, and the lessons a person approved. The guard and recall
compare the live state with it:

- an active rule set or rule file that differs: the guard asks before every Bash, shell and file edit
  call ("intern state changed outside intern; run `intern doctor`"), and recall shows only lessons a
  person approved or that came from a verified correction;
- a trust list that differs (or exists with no summary at all): project stores are not recalled.

It also keeps ``held``: every lesson id that was ever saved as untrusted. Recall and export treat a held
lesson as untrusted until its id is in ``approved``, whatever its file says, so removing the
``untrusted: true`` line from a lesson file does not make it recalled.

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


def entry_sha(entry: Any) -> str:
    """sha256 of a ``rules.cache`` entry in canonical JSON (sorted keys, no spaces)."""
    text = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record(home: Path, approved: Iterable[str] = ()) -> Dict[str, Any]:
    """Write the summary of the current state; ``approved`` adds lesson ids a person approved.

    Besides each active rule's file sha it keeps ``entries``: the sha of every ``rules.cache`` entry the
    guard enforces, so an edit to a pattern, ``unless`` or decision in the cache alone is caught."""
    from .fsutil import write_json
    from .rules import RuleBook

    old = load(home) or {}
    cache = RuleBook(home).refresh_cache()  # the cache and the summary come from the same read
    data = {"rules": dict(cache["active"]), "trust": _sha(home / TRUST),
            "entries": {str(e.get("id")): entry_sha(e) for e in cache["rules"] if isinstance(e, dict)},
            "approved": sorted(set(old.get("approved") or []) | set(approved)),
            "held": sorted(set(old.get("held") or []))}
    write_json(home / NAME, data)
    return data


def rules_ok(home: Path, active_sha: Dict[str, str]) -> bool:
    """The active rules (id -> sha256, from rules.cache) are the ones last recorded."""
    data = load(home)
    expected = (data or {}).get("rules") or {}
    return isinstance(expected, dict) and dict(expected) == dict(active_sha)


def entries_ok(home: Path, cache_rules: Any) -> Optional[bool]:
    """Every enforced cache entry is the one last recorded, none missing and none added. None when the
    summary predates ``entries`` (the guard then trusts only a cache rebuilt from the rule files)."""
    data = load(home) or {}
    expected = data.get("entries")
    if not isinstance(expected, dict):
        return None
    have = {str(e.get("id")): entry_sha(e) for e in cache_rules or [] if isinstance(e, dict)}
    return have == expected


def trust_ok(home: Path) -> bool:
    data = load(home)
    current = _sha(home / TRUST)
    if data is None:
        return current is None
    return data.get("trust") == current


def approved(home: Path) -> set:
    return set((load(home) or {}).get("approved") or [])


def hold(home: Path, ids: Iterable[str]) -> None:
    """Remember lesson ids saved as untrusted (``held``), keeping the rest of the summary as it is."""
    from .fsutil import write_json

    new = {str(i) for i in ids}
    data = load(home)
    if data is not None and new <= set(data.get("held") or []):
        return
    if data is None:
        if not (home / NAME).exists():
            data = {}
        else:
            return  # unreadable: leave it for `intern doctor`; the lesson file still says untrusted
    data["held"] = sorted(set(data.get("held") or []) | new)
    write_json(home / NAME, data)


def withheld(home: Path) -> set:
    """Lesson ids saved as untrusted that no person approved: never recalled or exported."""
    data = load(home) or {}
    return set(data.get("held") or []) - set(data.get("approved") or [])
