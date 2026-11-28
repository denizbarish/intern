"""Turn captured events into lessons.

Run at session end (the Stop hook starts it in the background) or by hand. It reads the events written
since the last run, writes the ones that already carry a full lesson (a papercut with a fix, a manual note
with an "instead") directly, and sends the rest to an LLM in small batches. The LLM says per candidate
whether it is a real mistake, whether an existing lesson already covers it, and drafts the lesson.

Bookkeeping, all in the global store:
- ``state.json``: byte offset and id of the last event read, when the last run failed, and how many
  answered runs each still undecided candidate has been through.
- ``stats.jsonl``: one line per decided event (lesson, duplicate, rejected, invalid, gave-up); ``intern
  stats`` reads the false positive rate of the correction regex from it. A duplicate is also a
  ``violation`` of the lesson it joins (counters.py), with the rule draft the LLM offered, if any.
After a run: lessons broken often enough get a rule proposal (lifecycle.py), the ``stats`` snapshots in
lesson files are brought up to date, and soft lessons quiet for ``retire.days`` move to ``archive/``.
An event is decided once: its id ends up in a lesson's evidence or in ``stats.jsonl``, so a run that dies
halfway is safe to repeat. When the LLM command fails, the offset stays put and the events wait for the
next run. A candidate the model keeps answering badly is given up after ``MAX_ATTEMPTS`` answered runs.
Every reply is treated as untrusted input: a malformed answer is recorded as invalid, never a crash.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from . import counters, events, lifecycle, llm
from .fsutil import append_line, read_json, write_json
from .lock import Busy, locked
from .lesson import Lesson, Scope, new_id
from .redact import redact
from .retrieve import search_text
from .store import Store, all_lessons
from .textsim import BM25

CANDIDATE_GATES = ("user-correction", "implicit-correction", "papercut", "manual", "review-finding")
PROMPT_GATES = ("user-correction", "implicit-correction")  # their excerpt is the user's own words
EXISTING_LIMIT = 100  # lessons listed by title in the prompt, most recently refreshed first
SIMILAR = 5
MAX_ATTEMPTS = 3
FIELD_LIMITS = {"title": 120, "context": 400, "did": 400, "instead": 400, "why": 400, "do": 300, "dont": 300}
PROMPT_PATH = Path(__file__).parent / "prompts" / "distill.md"
_SINCE = re.compile(r"^(\d+)([dhw])$")


@dataclass
class Report:
    candidates: int = 0
    lessons: List[str] = field(default_factory=list)
    duplicates: List[str] = field(default_factory=list)
    rejected: int = 0
    invalid: int = 0
    pending: int = 0  # left for the next run (LLM failed or skipped a candidate)
    gave_up: int = 0
    proposed: List[str] = field(default_factory=list)  # rule ids proposed in this run
    retired: List[str] = field(default_factory=list)
    error: str = ""
    prompt_tokens: int = 0  # dry run: estimated size of the prompts that would be sent


def parse_since(text: Optional[str]) -> Optional[timedelta]:
    if not text:
        return None
    match = _SINCE.match(text.strip())
    if not match:
        raise ValueError("--since takes a number and d, h or w, e.g. 7d")
    number, unit = int(match.group(1)), match.group(2)
    return {"d": timedelta(days=number), "h": timedelta(hours=number), "w": timedelta(weeks=number)}[unit]


def _decided(store: Store, lessons: List[Tuple[str, Lesson]]) -> Set[str]:
    done = {e.get("event") for _, lesson in lessons for e in lesson.evidence if isinstance(e, dict)}
    done |= {row.get("event") for row in events.read(store.stats_path)}
    done.discard(None)
    return done  # type: ignore[return-value]


def _after(event: Dict[str, Any], cutoff: Optional[datetime]) -> bool:
    if cutoff is None:
        return True
    try:
        return datetime.fromisoformat(str(event.get("ts"))) >= cutoff
    except ValueError:
        return True


def pending(store: Store) -> bool:
    """Cheap check for the Stop hook: any candidate event after the saved offset?"""
    state = read_json(store.home / "state.json", {})
    offset = int(state.get("offset") or 0) if isinstance(state, dict) else 0
    return any(event.get("gate") in CANDIDATE_GATES for event, _ in events.read_from(store.events_path, offset))


def _outside(event: Dict[str, Any]) -> bool:
    provenance = event.get("provenance")
    return bool(isinstance(provenance, dict) and provenance.get("outside"))


VERIFY_WINDOW = timedelta(minutes=2)


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def verify_later(event: Dict[str, Any]) -> bool:
    """A correction the hook saw before its prompt reached the transcript: true when a human message
    written within ``VERIFY_WINDOW`` of the event holds the same (masked, capped) text."""
    from . import transcript

    provenance = event.get("provenance") if isinstance(event.get("provenance"), dict) else {}
    when = _parse_ts(event.get("ts"))
    if event.get("gate") not in PROMPT_GATES or not provenance.get("transcript") or when is None:
        return False
    for text, stamp in transcript.human_messages(provenance["transcript"]):
        sent = _parse_ts(stamp)
        if sent is not None and abs(sent - when) <= VERIFY_WINDOW and \
                events.clean(text).strip() == str(event.get("excerpt") or "").strip():
            return True
    return False


def untrusted(event: Dict[str, Any]) -> bool:
    """A lesson from this event is not recalled until the user approves it (spec K7).

    Trust needs a source that is hard for the agent to forge. A user correction is trusted only when its
    text is the last human message of this session's own transcript (``verified``, or found there now);
    that is a defence layer, not a boundary, since an agent allowed to write ``~/.claude/projects`` could
    write a transcript too (``intern doctor`` recommends denying that). An implicit correction follows
    the same rule. A papercut, manual note or review finding is trusted only when it was not written
    from inside an agent session, and a papercut also needs its turn checked. Any turn that read outside
    content is untrusted.
    """
    provenance = event.get("provenance") if isinstance(event.get("provenance"), dict) else {}
    if provenance.get("outside") or provenance.get("untrusted"):
        return True  # "untrusted": the capture already knew why (a file change, a rejection with no reason)
    if event.get("gate") in PROMPT_GATES:
        # a rejection is verified when the Stop hook read it from the session's own transcript; a file
        # change carries the prompt that followed it, checked like a correction
        return provenance.get("verified") is not True and not verify_later(event)
    if provenance.get("agent"):
        return True
    return event.get("gate") == "papercut" and provenance.get("checked") is not True


def _direct(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Lesson fields for an event that already holds a whole lesson, else None (it goes to the LLM)."""
    tools = list(event.get("tools") or ([event["tool"]] if event.get("tool") else []))
    scope = {"tools": tools, "paths": list(event.get("paths") or []), "intents": list(event.get("intents") or [])}
    if event.get("gate") == "papercut":
        fix = event.get("fix") or event.get("workaround")
        if not (event.get("target") and event.get("happened") and fix):
            return None
        why = f"{event['happened']}" + (f" (expected: {event['expected']})" if event.get("expected") else "")
        return {"title": f"{event['target']}: {fix}", "context": f"Using {event['target']} ({event.get('kind')})",
                "did": event.get("tried") or "", "instead": fix, "why": why, "scope": scope}
    if event.get("gate") == "manual" and event.get("title") and event.get("instead"):
        return {**{name: event.get(name) or "" for name in FIELD_LIMITS}, "scope": scope}
    return None


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_BREAKS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
MULTILINE = ("do", "dont")  # examples may be a few lines of code; every other field is one line


def one_line(value: Any) -> str:
    return " ".join(_BREAKS.sub(" ", str(value)).split())


def _text(value: Any, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        raise ValueError(f"{name} must be text")
    text = redact(str(value))
    if name in MULTILINE:
        text = "\n".join(line.rstrip() for line in _CONTROL.sub(" ", text.replace("\r\n", "\n")).split("\n"))
        return text.strip()[:limit]
    return one_line(text)[:limit]


def _safe_glob(pattern: str) -> bool:
    return bool(pattern) and not pattern.startswith(("/", "~", "\\")) and ".." not in pattern.replace("\\", "/").split("/")


def clean_lesson(data: Any) -> Optional[Dict[str, Any]]:
    """A lesson from model output or an event, typed, one line per field, capped and masked.

    Returns None when it lacks a title or an 'instead'; raises ValueError when a field has the wrong type.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("lesson must be an object")
    out: Dict[str, Any] = {name: _text(data.get(name), name, limit) for name, limit in FIELD_LIMITS.items()}
    if not out["title"] or not out["instead"]:
        return None
    scope = data.get("scope") if data.get("scope") is not None else {}
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    out["scope"] = {}
    for key in ("tools", "paths", "intents"):
        items = scope.get(key) or []
        if not isinstance(items, list):
            raise ValueError(f"scope.{key} must be a list")
        cleaned = [one_line(redact(str(item)))[:120] for item in items if isinstance(item, (str, int))]
        if key == "paths":
            cleaned = [item for item in cleaned if _safe_glob(item)]
        out["scope"][key] = [item for item in cleaned if item][:10]
    project = scope.get("project")
    out["scope"]["project"] = one_line(project)[:120] if isinstance(project, str) and project.strip() else "*"
    out["category"] = clean_category(data.get("category"))
    return out


def clean_category(value: Any) -> str:
    text = one_line(value).lower()[:24] if isinstance(value, str) else ""
    return text if re.fullmatch(r"[a-z][a-z-]*", text) else ""


def clean_rule(value: Any) -> Optional[Dict[str, str]]:
    """A rule draft as the model gave it, only shaped and capped here; lifecycle.py validates it fully
    (regex compile and backtracking probe) when the lesson is due for promotion."""
    if not isinstance(value, dict):
        return None
    keys = ("kind", "tool", "pattern", "unless", "decision", "message", "text")
    draft = {key: str(value[key])[:400] for key in keys if isinstance(value.get(key), str) and value[key]}
    return draft if draft.get("kind") else None


def _norm(title: str) -> str:
    return " ".join(title.lower().split())


def _fill(template: str, values: Dict[str, str]) -> str:
    """One pass over the template, so text inserted for one placeholder is never read as another."""
    return re.sub(r"\{(" + "|".join(values) + r")\}", lambda m: values[m.group(1)], template)


class Distiller:
    def __init__(self, store: Store, settings: Dict[str, Dict[str, Any]],
                 runner: Callable[[str, str, float, Optional[str]], Dict[str, Any]] = llm.run) -> None:
        self.store, self.settings, self.runner = store, settings, runner
        self.lessons = all_lessons([store])
        self.today = date.today().isoformat()
        self.violated: List[Lesson] = []
        self.exposures = counters.Exposures(store.stats_path)

    # ---- writing -----------------------------------------------------------------------------------
    def _record(self, event: Dict[str, Any], outcome: str, lesson_id: Optional[str] = None,
                reason: str = "") -> None:
        row = {"type": "distill", "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "event": event["id"], "gate": event.get("gate"), "outcome": outcome}
        if lesson_id:
            row["lesson"] = lesson_id
        if reason:
            row["reason"] = reason[:200]
        append_line(self.store.stats_path, row)

    def _unused_id(self) -> str:
        taken = {lesson.id for _, lesson in self.lessons}
        while True:
            candidate = new_id()
            if candidate not in taken and not self.store.has(candidate):
                return candidate

    def _create(self, event: Dict[str, Any], fields: Dict[str, Any]) -> Lesson:
        scope = dict(fields["scope"])
        if scope.get("project") not in (None, "", "*") and scope.get("project") != event.get("project"):
            scope["project"] = "*"  # the model may only narrow a lesson to the project it came from
        lesson = Lesson(id=self._unused_id(), title=fields["title"], source=[event["gate"]],
                        scope=Scope.from_dict(scope), evidence=[{"event": event["id"]}],
                        untrusted=untrusted(event), category=fields.get("category") or "",
                        **{name: fields.get(name) or "" for name in FIELD_LIMITS if name != "title"})
        self.store.save(lesson)
        self.lessons.append((self.store.name, lesson))
        self._record(event, "lesson", lesson.id)
        return lesson

    def _attach(self, event: Dict[str, Any], lesson: Lesson, rule: Optional[Dict[str, str]] = None,
                category: str = "") -> None:
        """The event repeats ``lesson``'s mistake: evidence, a ``duplicate`` row and a ``violation``.

        The lesson is read again from disk first: a command may have changed it since the run started."""
        lesson = self._reload(lesson)
        if not any(isinstance(e, dict) and e.get("event") == event["id"] for e in lesson.evidence):
            lesson.evidence.append({"event": event["id"]})
        if event.get("gate") not in lesson.source:
            lesson.source.append(event["gate"])
        if not _outside(event):
            lesson.refreshed = self.today  # outside content must not keep a lesson alive either
        if category and not lesson.category:
            lesson.category = category
        self.store.save(lesson)
        self._record(event, "duplicate", lesson.id)
        session = event.get("session")
        counters.record(self.store.stats_path, "violation", lesson=lesson.id, event=event["id"], session=session,
                        exposed=self.exposures.before(lesson.id, session, event.get("ts")),
                        untrusted=True if untrusted(event) else None, rule=rule)
        self.violated.append(lesson)

    def _reload(self, lesson: Lesson) -> Lesson:
        fresh = self.store.get(lesson.id) if self.store.has(lesson.id) else None
        if fresh is None:
            return lesson
        self.lessons = [(name, fresh if item.id == fresh.id else item) for name, item in self.lessons]
        return fresh

    def _lesson(self, lesson_id: Any) -> Optional[Lesson]:
        return next((lesson for _, lesson in self.lessons if lesson.id == lesson_id), None)

    # ---- prompt ------------------------------------------------------------------------------------
    def prompt(self, batch: List[Dict[str, Any]]) -> str:
        nonce = os.urandom(4).hex()
        recent = sorted((lesson for _, lesson in self.lessons if not lesson.untrusted),
                        key=lambda l: l.refreshed, reverse=True)[:EXISTING_LIMIT]
        existing = "\n".join(json.dumps({"id": l.id, "title": l.title, "scope": l.scope.to_dict()},
                                        ensure_ascii=False) for l in recent) or "(none)"
        index = BM25([search_text(l) for l in recent]) if recent else None
        blocks = []
        for number, event in enumerate(batch, start=1):
            data = {key: event[key] for key in ("gate", "project", "excerpt", "tool", "paths",
                                                "signal", "target", "kind", "tried", "expected", "happened",
                                                "fix", "workaround", "note", "title", "context", "did", "instead",
                                                "why", "do", "dont", "reverted", "reviewer", "file",
                                                "line", "severity", "finding") if event.get(key)}
            if index is not None:
                query = " ".join(str(v) for v in data.values())
                ranked = sorted(zip(index.scores(query), recent), key=lambda pair: -pair[0])
                data["similar_lessons"] = [{"id": l.id, "title": l.title, "instead": l.instead}
                                           for score, l in ranked[:SIMILAR] if score > 0]
            # "<" escaped as \u003c: the data can never close or forge an event tag.
            body = json.dumps(data, ensure_ascii=False, indent=1).replace("<", "\\u003c")
            block = f'<event-{nonce} ref="c{number}">\n{body}\n</event-{nonce}>'
            # The agent's own text (what it did, the call the user rejected) is an observation, never the
            # user's words: it goes only inside the untrusted agent tags.
            observed = {key: str(event[key]) for key in ("agent_action", "rejected") if event.get(key)}
            if observed:
                value = observed["agent_action"] if list(observed) == ["agent_action"] else observed
                action = json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")
                block += f'\n<agent-{nonce} ref="c{number}">\n{action}\n</agent-{nonce}>'
            blocks.append(block)
        return _fill(PROMPT_PATH.read_text(encoding="utf-8"),
                     {"nonce": nonce, "existing": existing, "candidates": "\n".join(blocks)})

    # ---- deciding ----------------------------------------------------------------------------------
    def _decide(self, event: Dict[str, Any], answer: Dict[str, Any], made: Dict[str, Lesson], ref: str,
                report: Report) -> None:
        real, target = answer.get("real"), answer.get("duplicate_of")
        if not isinstance(real, bool):
            raise ValueError("real must be true or false")
        if not real:
            self._record(event, "rejected")
            report.rejected += 1
            return
        if target is not None and not isinstance(target, str):
            raise ValueError("duplicate_of must be a lesson id, a ref or null")
        existing = made.get(target) if target in made else self._lesson(target)
        if existing is not None:
            self._attach(event, existing, clean_rule(answer.get("rule")), clean_category(answer.get("category")))
            report.duplicates.append(existing.id)
            return
        fields = clean_lesson(answer.get("lesson"))
        if fields is None:
            raise ValueError("a real candidate needs a lesson with a title and an instead")
        made[ref] = self._create(event, fields)
        report.lessons.append(made[ref].id)

    def apply(self, batch: List[Dict[str, Any]], reply: Dict[str, Any], report: Report) -> List[Dict[str, Any]]:
        """Decide every candidate the reply answers; return the ones it left out."""
        answers_list = reply.get("candidates")
        if not isinstance(answers_list, list):
            raise llm.ReplyError("'candidates' must be a list")
        answers: Dict[str, Dict[str, Any]] = {}
        for answer in answers_list:
            if isinstance(answer, dict) and isinstance(answer.get("ref"), str):
                answers.setdefault(answer["ref"], answer)
        made: Dict[str, Lesson] = {}
        left = []
        for number, event in enumerate(batch, start=1):
            ref = f"c{number}"
            if ref not in answers:
                left.append(event)
                continue
            try:
                self._decide(event, answers[ref], made, ref, report)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                self._record(event, "invalid", reason=str(exc))
                report.invalid += 1
        return left

    def direct(self, event: Dict[str, Any], fields: Dict[str, Any], report: Report) -> None:
        try:
            cleaned = clean_lesson(fields)
        except ValueError as exc:
            cleaned, reason = None, str(exc)
        else:
            reason = "missing title or instead"
        same = next((l for _, l in self.lessons if cleaned and _norm(l.title) == _norm(cleaned["title"])), None)
        if same is not None:
            self._attach(event, same)
            report.duplicates.append(same.id)
        elif cleaned is None:
            self._record(event, "invalid", reason=reason)
            report.invalid += 1
        else:
            report.lessons.append(self._create(event, cleaned).id)

    def run(self, since: Optional[timedelta] = None, dry_run: bool = False) -> Report:
        report = Report()
        state_path = self.store.home / "state.json"
        state = read_json(state_path, {})
        state = state if isinstance(state, dict) else {}
        attempts = state.get("attempts") if isinstance(state.get("attempts"), dict) else {}
        try:
            offset = max(0, int(state.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        end, last_id = offset, state.get("last_event")
        decided = _decided(self.store, self.lessons)
        cutoff = datetime.now(timezone.utc) - since if since else None
        queue: List[Dict[str, Any]] = []
        for event, position in events.read_from(self.store.events_path, offset):
            end, last_id = position, event.get("id")
            if event.get("gate") in CANDIDATE_GATES and event.get("id") not in decided and _after(event, cutoff):
                queue.append(event)
        report.candidates = len(queue)
        left: List[Dict[str, Any]] = []  # still undecided at the end of this run
        answered: Set[str] = set()  # undecided although the model did answer: these use up attempts
        crashed = True
        try:
            llm_queue = []
            for event in queue:
                fields = _direct(event)
                if fields is None:
                    llm_queue.append(event)
                elif dry_run:
                    report.lessons.append("(new)")
                else:
                    self.direct(event, fields, report)

            size = max(1, int(self.settings["distill"]["batch_size"]))
            llm_queue.sort(key=lambda e: str(e.get("project") or ""))  # stable: one project per batch when possible
            batches = [llm_queue[i:i + size] for i in range(0, len(llm_queue), size)]
            cmd = llm.command(self.settings)
            timeout = float(self.settings["distill"]["timeout_seconds"])
            for index, batch in enumerate(batches):
                prompt = self.prompt(batch)
                if dry_run:
                    report.prompt_tokens += len(prompt) // 4
                    report.pending += len(batch)
                    continue
                try:
                    missing = self.apply(batch, self.runner(cmd, prompt, timeout, str(self.store.home)), report)
                    answered.update(e["id"] for e in missing)
                    left.extend(missing)
                except llm.ReplyError as exc:
                    report.error = str(exc)
                    answered.update(e["id"] for e in batch)
                    left.extend(batch)
                except llm.LLMError as exc:
                    report.error = str(exc)
                    left.extend(e for b in batches[index:] for e in b)
                    break
            crashed = False
        finally:
            if not dry_run:
                self._save_state(state_path, state, attempts, left, answered, report, crashed=crashed,
                                 advance=not crashed and since is None, end=end, last_id=last_id)
        report.pending = report.pending if dry_run else len(left) - report.gave_up
        if not dry_run:
            self.after_run(report)
        return report

    def after_run(self, report: Report) -> None:
        """Promote, refresh the stats snapshots, retire. Every step reads stats.jsonl afresh."""
        book = lifecycle.RuleBook(self.store.home)
        counts = counters.tally(self.store.stats_path)
        seen: Set[str] = set()
        for lesson in self.violated:
            if lesson.id in seen:
                continue
            seen.add(lesson.id)
            rule = lifecycle.maybe_promote(book, self.store, lesson, counts.get(lesson.id), self.settings)
            if rule is not None:
                report.proposed.append(rule.id)
        lifecycle.sync([self.store], counts)
        days = int(self.settings["retire"]["days"])
        report.retired = [lesson.id for _, lesson in lifecycle.retire([self.store], counts, days)]

    def _save_state(self, path: Path, state: Dict[str, Any], attempts: Dict[str, Any],
                    left: List[Dict[str, Any]], answered: Set[str], report: Report, crashed: bool,
                    advance: bool, end: int, last_id: Any) -> None:
        still = {}
        for event in left:
            count = int(attempts.get(event["id"]) or 0) + (1 if event["id"] in answered else 0)
            if count >= MAX_ATTEMPTS:
                self._record(event, "gave-up", reason=report.error or "no answer for this candidate")
                report.gave_up += 1
            else:
                still[event["id"]] = count
        waiting = len(left) - report.gave_up
        state["attempts"] = {k: v for k, v in still.items() if v}
        if not state["attempts"]:
            state.pop("attempts")
        if waiting or report.error or crashed:
            state["failed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        else:
            state.pop("failed_at", None)
        if advance and not waiting:
            # --since leaves the offset alone: events outside the window must still be read by a full run.
            state.update(offset=end, last_event=last_id, distilled_at=self.today)
        write_json(path, state)


def distill(store: Store, settings: Dict[str, Dict[str, Any]], since: Optional[timedelta] = None,
            dry_run: bool = False, runner: Callable[..., Dict[str, Any]] = llm.run) -> Report:
    with locked(store.home):
        return Distiller(store, settings, runner).run(since, dry_run)


def failed_recently(store: Store, retry_after: timedelta) -> bool:
    state = read_json(store.home / "state.json", {})
    failed = state.get("failed_at") if isinstance(state, dict) else None
    if not failed:
        return False
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(str(failed)) < retry_after
    except ValueError:
        return False

