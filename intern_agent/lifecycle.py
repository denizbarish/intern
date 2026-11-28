"""A lesson's life after it is written (spec 4): promotion to a rule, approval, retirement.

- **Promote.** When a soft lesson has been broken ``promote.threshold`` times (``critical_threshold`` for
  the critical categories), it becomes ``rule-proposed`` and a rule draft is written with status
  ``proposed``. The draft is the newest valid one the distill LLM gave for this lesson, else an
  ``instruction`` made from the lesson itself. A lesson that already has a rule file (in any status,
  rejected included) is never proposed again; untrusted lessons are never proposed (spec K7).
- **Approve, reject, disable.** Only a person decides (spec K2): see cli.py for the terminal checks.
- **Retire.** A soft lesson shown at least once and not broken for ``retire.days`` moves to
  ``archive/``; ``restore`` brings it back. Rules never retire, they are disabled.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import counters, events
from .counters import Counts
from .lesson import Lesson
from .rules import Rule, RuleBook, validate_draft
from .fsutil import private_dir
from .store import Store


def is_critical(lesson: Lesson, settings: Dict[str, Dict[str, Any]]) -> bool:
    critical = set(settings["promote"]["critical_categories"])
    return lesson.category in critical or bool(critical & set(lesson.scope.intents))


def threshold(lesson: Lesson, settings: Dict[str, Dict[str, Any]]) -> int:
    key = "critical_threshold" if is_critical(lesson, settings) else "threshold"
    return max(1, int(settings["promote"][key]))


def fallback_draft(lesson: Lesson) -> Dict[str, Any]:
    text = lesson.title + (f": {lesson.instead}" if lesson.instead and lesson.instead not in lesson.title else "")
    return validate_draft({"kind": "instruction", "text": text}, probe=False)


def drafts_for(stats_path: Path, lesson_id: str) -> List[Dict[str, Any]]:
    """Distinct rule drafts the LLM attached to this lesson's trusted violations, newest first."""
    found = [row["rule"] for row in events.read(stats_path)
             if row.get("type") == "violation" and row.get("lesson") == lesson_id and not row.get("untrusted")
             and isinstance(row.get("rule"), dict)]
    out: List[Dict[str, Any]] = []
    for draft in reversed(found):
        if draft not in out:
            out.append(draft)
    return out[:3]  # each check can take a probe run; three tries are plenty


def propose(book: RuleBook, store: Store, lesson: Lesson, draft: Dict[str, Any], source: str) -> Rule:
    rule = Rule(id=book.unused_id(), lesson=lesson.id, kind=draft["kind"], tool=draft.get("tool", ""),
                pattern=draft.get("pattern", ""), unless=draft.get("unless", ""), decision=draft.get("decision", ""),
                message=draft.get("message", ""), text=draft.get("text", ""), source=source)
    book.save(rule)
    lesson.kind = "rule-proposed"
    store.save(lesson)
    counters.record(book.home / "stats.jsonl", "rule-proposed", rule=rule.id, lesson=lesson.id, source=source)
    return rule


def maybe_promote(book: RuleBook, store: Store, lesson: Lesson, counts: Optional[Counts],
                  settings: Dict[str, Dict[str, Any]]) -> Optional[Rule]:
    lesson = store.get(lesson.id) if store.has(lesson.id) else None  # the file, not a stale copy
    if lesson is None:
        return None
    if lesson.kind != "soft" or lesson.untrusted or counts is None:
        return None
    if counts.counted_violations < threshold(lesson, settings) or book.for_lesson(lesson.id):
        return None
    for raw in drafts_for(book.home / "stats.jsonl", lesson.id):
        try:
            return propose(book, store, lesson, validate_draft(raw), "llm")
        except ValueError as exc:
            counters.record(book.home / "stats.jsonl", "rule-draft-invalid", lesson=lesson.id, reason=str(exc)[:200])
    return propose(book, store, lesson, fallback_draft(lesson), "fallback")


def find_lesson(stores: List[Store], lesson_id: str) -> Tuple[Optional[Store], Optional[Lesson]]:
    for store in stores:
        if store.has(lesson_id):
            return store, store.get(lesson_id)
    return None, None


def _set_lesson_kind(stores: List[Store], lesson_id: str, kind: str) -> None:  # reads the file afresh
    store, lesson = find_lesson(stores, lesson_id)
    if lesson is not None and store is not None:
        lesson.kind = kind
        store.save(lesson)


def set_status(book: RuleBook, stores: List[Store], rule: Rule, status: str) -> Rule:
    """Move a rule to ``status`` and its lesson to the matching kind, and record the new state in
    ``integrity.json``. The caller holds the store lock and has a person's confirmation."""
    from . import integrity

    rule = book.get(rule.id) or rule  # read again: the file may have changed since it was shown
    allowed = {"active": ("proposed", "disabled"), "rejected": ("proposed",), "disabled": ("active",)}
    if rule.status not in allowed[status]:
        raise ValueError(f"{rule.id} is {rule.status}; only a {' or '.join(allowed[status])} rule can become {status}")
    rule.status = status
    if status == "active":
        rule.approved = counters.now()
    book.save(rule)
    _set_lesson_kind(stores, rule.lesson, "rule" if status == "active" else "soft")
    counters.record(book.home / "stats.jsonl", f"rule-{status}", rule=rule.id, lesson=rule.lesson)
    integrity.record(book.home)
    return rule


class NotConfirmed(ValueError):
    """A person did not confirm on the terminal; nothing was changed."""


def open_rules(book: RuleBook, lesson_id: str) -> List[Rule]:
    return [rule for rule in book.for_lesson(lesson_id) if rule.status in ("active", "proposed")]


def close_rules_for(book: RuleBook, lesson_id: str,
                    confirm: Optional[Callable[[str, str], Tuple[bool, str]]] = None) -> List[Rule]:
    """The lesson is going away (``intern rm``): its active rules are disabled and open proposals rejected.

    Turning a rule off weakens the guard, so a person confirms first on /dev/tty by typing the lesson id,
    the same check as ``disable-rule`` (agentenv.py). Without that, NotConfirmed is raised and no rule
    changes. A lesson with no open rule needs no confirmation."""
    from . import agentenv, integrity

    found = open_rules(book, lesson_id)
    if not found:
        return []
    ids = ", ".join(rule.id for rule in found)
    ok, why = (confirm or agentenv.person_confirms)(f"Remove {lesson_id} and turn off its rules {ids}?", lesson_id)
    if not ok:
        raise NotConfirmed(f"{lesson_id} has rules {ids}; {why}")
    closed = []
    for rule in found:
        rule = book.get(rule.id) or rule
        target = {"active": "disabled", "proposed": "rejected"}.get(rule.status)
        if target:
            rule.status = target
            book.save(rule)
            counters.record(book.home / "stats.jsonl", f"rule-{target}", rule=rule.id, lesson=lesson_id,
                            reason="lesson removed")
            closed.append(rule)
    if closed:
        integrity.record(book.home)
    return closed


def _day(stamp: str) -> Optional[date]:
    try:
        return date.fromisoformat(stamp[:10])
    except ValueError:
        return None


def retirable(store: Store, counts: Dict[str, Counts], days: int, today: Optional[date] = None) -> List[Lesson]:
    today = today or date.today()
    out = []
    for lesson, _ in store.all():
        if lesson is None or lesson.kind != "soft":
            continue
        c = counts.get(lesson.id)
        if c is None or c.exposures < 1:
            continue
        clocks = [d for d in (_day(lesson.refreshed), _day(lesson.created), _day(c.last_violation)) if d]
        if clocks and (today - max(clocks)).days >= days:
            out.append(lesson)
    return out


def retire(stores: List[Store], counts: Dict[str, Counts], days: int, dry_run: bool = False,
           today: Optional[date] = None) -> List[Tuple[Store, Lesson]]:
    done = []
    for store in stores:
        if not store.trusted:
            continue
        for lesson in retirable(store, counts, days, today):
            if not dry_run:
                archive = private_dir(store.home / "archive")
                os.replace(store.lessons_dir / f"{lesson.id}.md", archive / f"{lesson.id}.md")
                events.append(store.events_path, "retired", lesson=lesson.id)
            done.append((store, lesson))
        if done and not dry_run:
            store.refresh_tools_cache()
    return done


def restore(stores: List[Store], lesson_id: str) -> Optional[Tuple[Store, Lesson]]:
    for store in stores:
        path = store.home / "archive" / f"{lesson_id}.md"
        if not path.exists():
            continue
        lesson = Lesson.from_text(path.read_text(encoding="utf-8"))
        if lesson.id != lesson_id:
            raise ValueError(f"archive/{path.name} holds id {lesson.id}")
        lesson.refreshed = date.today().isoformat()  # else the next distill retires it again
        store.save(lesson)
        path.unlink()
        events.append(store.events_path, "restored", lesson=lesson_id)
        return store, lesson
    return None


def sync(stores: List[Store], counts: Dict[str, Counts]) -> int:
    """Rewrite the ``stats`` snapshot in lesson files where it is behind, once per distill run. Each
    lesson is read from disk just before it is written. Rule hits are never written to files."""
    changed = 0
    for store in stores:
        for lesson, _ in store.all():
            if lesson is None:
                continue
            c = counts.get(lesson.id) or Counts()
            if (lesson.exposures, lesson.violations) != (c.exposures, c.violations):
                lesson.exposures, lesson.violations = c.exposures, c.violations
                store.save(lesson)
                changed += 1
    return changed


def since_cutoff(delta: Optional[timedelta]) -> Optional[datetime]:
    return datetime.now(timezone.utc) - delta if delta else None
