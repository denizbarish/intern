"""Exposure and violation counts, read from ``stats.jsonl``.

``stats.jsonl`` in the global store is the single source of truth (append-only, one JSON line per fact):

- ``exposure``: recall put a lesson into the agent's context (written by the hooks, one line per lesson).
- ``violation``: distill linked a new event to an existing lesson, so the mistake happened again.
  ``exposed`` says whether the lesson had been shown in that session: shown and still broken is the
  compliance failure TellOnce measures. ``untrusted`` marks an event the agent could have forged or that
  came from a turn that read outside content; it is counted in reports but never pushes a lesson toward
  a rule (spec K7).
- ``blocked``: guard stopped a tool call with an active rule (an attempt prevented, not a violation).
- ``distill`` rows (stage 1) and rule lifecycle rows (``rule-proposed``, ``rule-approved``, ...).

The ``stats`` field in a lesson file and ``hits`` in a rule file are snapshots that distill rewrites from
here; hooks never rewrite a lesson file. This module imports only what a hook needs anyway.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import events
from .fsutil import append_line


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class Counts:
    exposures: int = 0
    violations: int = 0  # every repeat, outside ones included
    counted_violations: int = 0  # repeats that count toward promotion (trusted events only)
    exposed_violations: int = 0
    blocked: int = 0
    last_seen: str = ""
    last_violation: str = ""

    @property
    def compliance(self) -> Optional[float]:
        """1 - exposed violations / exposures; None before the first exposure."""
        if not self.exposures:
            return None
        return max(0.0, 1 - self.exposed_violations / self.exposures)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["compliance"] = None if self.compliance is None else round(self.compliance, 3)
        return data


def _after(row: Dict[str, Any], since: Optional[datetime]) -> bool:
    if since is None:
        return True
    try:
        stamp = datetime.fromisoformat(str(row.get("ts")))
    except ValueError:
        return False
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)) >= since


def rows(stats_path: Path, since: Optional[datetime] = None) -> List[Dict[str, Any]]:
    return [row for row in events.read(stats_path) if _after(row, since)]


def tally(stats_path: Path, since: Optional[datetime] = None,
          data: Optional[Iterable[Dict[str, Any]]] = None) -> Dict[str, Counts]:
    """Counts per lesson id."""
    out: Dict[str, Counts] = {}
    for row in (rows(stats_path, since) if data is None else data):
        lesson, kind = row.get("lesson"), row.get("type")
        if not isinstance(lesson, str) or kind not in ("exposure", "violation", "blocked"):
            continue
        counts = out.setdefault(lesson, Counts())
        ts = str(row.get("ts") or "")
        counts.last_seen = max(counts.last_seen, ts)
        if kind == "exposure":
            counts.exposures += 1
        elif kind == "blocked":
            counts.blocked += 1
        else:
            counts.violations += 1
            counts.counted_violations += 0 if row.get("untrusted") else 1
            counts.exposed_violations += 1 if row.get("exposed") else 0
            counts.last_violation = max(counts.last_violation, ts)
    return out


def rule_hits(stats_path: Path) -> Dict[str, int]:
    hits: Dict[str, int] = {}
    for row in events.read(stats_path):
        if row.get("type") == "blocked" and isinstance(row.get("rule"), str):
            hits[row["rule"]] = hits.get(row["rule"], 0) + 1
    return hits


def record_exposures(stats_path: Path, lesson_ids: Iterable[str], session: Any, hook: str) -> None:
    session = session if isinstance(session, str) else None
    for lesson_id in lesson_ids:
        append_line(stats_path, {"type": "exposure", "lesson": lesson_id, "session": session, "ts": now(),
                                 "hook": hook})


def _when(value: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


class Exposures:
    """When each lesson was shown in each session, read from ``stats.jsonl`` in one pass."""

    def __init__(self, stats_path: Path) -> None:
        self.shown: Dict[tuple, List[datetime]] = {}
        for row in events.read(stats_path):
            when = _when(row.get("ts"))
            if row.get("type") == "exposure" and isinstance(row.get("session"), str) and when is not None:
                self.shown.setdefault((row.get("lesson"), row["session"]), []).append(when)

    def before(self, lesson_id: str, session: Any, event_ts: Any) -> bool:
        """Was ``lesson_id`` shown in ``session`` strictly before the event? An exposure written after
        the event (the same prompt that carried the correction also recalled the lesson) does not count:
        the agent had not seen the lesson when it made the mistake."""
        when = _when(event_ts)
        if not isinstance(session, str) or not session or when is None:
            return False
        return any(shown < when for shown in self.shown.get((lesson_id, session), ()))


def record(stats_path: Path, kind: str, **fields: Any) -> None:
    append_line(stats_path, dict({"type": kind, "ts": now()}, **{k: v for k, v in fields.items() if v is not None}))
