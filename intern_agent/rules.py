"""Rules: lessons made binding (spec 8), and the checks a rule draft must pass.

A rule is ``rules/<R-id>.md`` in the global store: frontmatter like a lesson's, plus a short body for
people. ``status`` moves proposed -> active (``intern approve-rule``) -> disabled, or proposed -> rejected.
A rejected rule file stays as the record that this lesson's rule was turned down, so it is never proposed
again. Only ``hook-check`` rules run (guard.py); ``instruction`` rules go to ``intern export``; ``lint``,
``test`` and ``skill-patch`` rules are suggestions a person applies by hand. How often a rule fired is
counted from ``stats.jsonl`` (``blocked`` lines), never stored in the rule file.

A draft can come from the distill LLM, so it is untrusted input. Python's ``re`` cannot be interrupted
once a match runs, so every pattern passes two checks before it can reach the guard:

1. **Structure** (``redos_shape``): the parsed pattern may not nest a repeat inside a repeat (``(a+)+``,
   ``(x*)*``) or repeat a choice whose branches can start with the same character (``(a|ab)*``). This
   runs again every time a rule file is loaded, so a hand-edited rule cannot bring a bad pattern in.
2. **Probe** (``backtracking_risk``): in a child process killed at a deadline, the pattern runs on hostile
   inputs built from its own literal characters and runs, at 25 KB and at 50 KB. It is refused when the
   50 KB run takes over ``PROBE_MS`` (500 ms), or when doubling the input multiplies the time by more
   than ``PROBE_GROWTH`` while the time is large enough to measure: that is cubic or exponential growth.
   Quadratic growth (a factor of about 4, as in ``git push.*--force`` on a long line) is accepted; the
   structure check already refuses the catastrophic shapes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

try:  # Python 3.11+ keeps the parser here; 3.9 and 3.10 only have the (later deprecated) public module
    from re import _parser as sre_parse  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - depends on the Python version
    import sre_parse  # type: ignore[no-redef]

from . import frontmatter
from .fsutil import max_mtime, private_dir, write_stamped
from .guard import CACHE, MAX_SUBJECT
from .redact import redact

RULE_KINDS = ("hook-check", "instruction", "lint", "test", "skill-patch")
STATUSES = ("proposed", "active", "disabled", "rejected")
DECISIONS = ("ask", "deny")
MAX_PATTERN = 300
MAX_MESSAGE = 200
MAX_TEXT = 300
PROBE_MS = 500  # on the 50 KB input
PROBE_GROWTH = 6.0  # time(2n) / time(n); quadratic is about 4, cubic 8
PROBE_FLOOR_MS = 100.0  # below this a ratio is timer noise (a busy machine, a GC pause)
PROBE_DEADLINE = 2.0  # seconds per pattern for the whole probe run; a stuck match is killed here
_ID = re.compile(r"R-[0-9a-f]{6,32}")
_TOOL = re.compile(r"\*|[A-Za-z_][A-Za-z0-9_.-]{0,80}")
_BREAKS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_REPEATS = {sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT}
_WILD = None  # first-character set that may be anything

# Runs in a child process: time each hostile input, stop at the first one over the limit.
_PROBE = r"""
import json, random, re, sys, time
jobs, size, limit = json.loads(sys.stdin.read()), int(sys.argv[1]), float(sys.argv[2])
growth, floor = float(sys.argv[3]), float(sys.argv[4])
def inputs(units, n):
    rnd = random.Random(7)
    out = []
    for unit in units:
        text = unit * max(1, n // len(unit))
        out += [text, text + "\x00", text + "\n!"]
    chars = sorted({c for u in units for c in u})
    out.append("".join(rnd.choice(chars + ["\n", "\t", "!"]) for _ in range(n)))
    return out
def timed(rx, text):
    started = time.perf_counter()
    rx.search(text)
    return (time.perf_counter() - started) * 1000
for pattern, units in jobs:
    rx = re.compile(pattern, re.M)
    for half, full in zip(inputs(units, size // 2), inputs(units, size)):
        small = timed(rx, half)
        if small > limit:
            print(json.dumps({"slow": pattern, "ms": round(small)}))
            sys.exit(0)
        big = timed(rx, full)
        if big > floor and big <= limit:  # measure again before calling it a growth: the fastest of two
            small, big = min(small, timed(rx, half)), min(big, timed(rx, full))
        if big > limit or (big > floor and big / max(small, 0.01) > growth):
            print(json.dumps({"slow": pattern, "ms": round(big), "growth": round(big / max(small, 0.01), 1)}))
            sys.exit(0)
print(json.dumps({"ok": True}))
"""


def new_id() -> str:
    return "R-" + os.urandom(3).hex()


def valid_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def one_line(value: Any, limit: int) -> str:
    return " ".join(_BREAKS.sub(" ", redact(str(value or ""))).split())[:limit]


# ---- structure ---------------------------------------------------------------------------------------
def _parse(pattern: str):
    return sre_parse.parse(pattern, re.M)


def _body(op, av) -> List[Any]:
    """Sub-patterns directly under one node."""
    if op in _REPEATS or op == getattr(sre_parse, "POSSESSIVE_REPEAT", object()):
        return [av[2]]
    if op == sre_parse.SUBPATTERN:
        return [av[-1]]
    if op == sre_parse.BRANCH:
        return list(av[1])
    if op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
        return [av[1]]
    if op == getattr(sre_parse, "ATOMIC_GROUP", object()):
        return [av]
    if op == sre_parse.GROUPREF_EXISTS:
        return [part for part in av[1:] if part is not None]
    return []


def _repeats_many(op, av) -> bool:
    return op in _REPEATS and av[1] > 1


def _has_repeat(sub) -> bool:
    for op, av in sub:
        if _repeats_many(op, av) or any(_has_repeat(child) for child in _body(op, av)):
            return True
    return False


def _first(sub) -> Optional[Set[str]]:
    """Characters a sub-pattern can start with (None: any character). Empty set: may match nothing."""
    out: Set[str] = set()
    for op, av in sub:
        if op == sre_parse.AT:
            continue
        if op == sre_parse.LITERAL:
            return out | {chr(av)}
        if op == sre_parse.IN:
            chars: Set[str] = set()
            for item_op, item_av in av:
                if item_op == sre_parse.LITERAL:
                    chars.add(chr(item_av))
                elif item_op == sre_parse.RANGE and item_av[1] - item_av[0] < 256:
                    chars |= {chr(c) for c in range(item_av[0], item_av[1] + 1)}
                else:
                    return _WILD  # a category, a negation or a wide range
            return out | chars
        if op == sre_parse.SUBPATTERN:
            inner = _first(av[-1])
        elif op == sre_parse.BRANCH:
            inner = set()
            for branch in av[1]:
                part = _first(branch)
                if part is _WILD:
                    return _WILD
                inner |= part
        elif op in _REPEATS:
            inner = _first(av[2])
            if inner is _WILD:
                return _WILD
            if av[0] == 0:
                out |= inner
                continue  # may match nothing: the next item can start the match too
        else:
            return _WILD
        if inner is _WILD:
            return _WILD
        return out | inner
    return out


def _overlapping_branches(sub) -> bool:
    for op, av in sub:
        if op == sre_parse.BRANCH:
            firsts = [_first(branch) for branch in av[1]]
            for i, left in enumerate(firsts):
                for right in firsts[i + 1:]:
                    if left is _WILD or right is _WILD or left & right or not left or not right:
                        return True
        if any(_overlapping_branches(child) for child in _body(op, av)):
            return True
    return False


def redos_shape(pattern: str) -> Optional[str]:
    """Why the pattern's shape can backtrack exponentially, or None."""
    def walk(sub) -> Optional[str]:
        for op, av in sub:
            if _repeats_many(op, av):
                if _has_repeat(av[2]):
                    return "a repeat inside a repeat, such as (a+)+"
                if _overlapping_branches(av[2]):
                    return "a repeated choice whose branches overlap, such as (a|ab)*"
            for child in _body(op, av):
                found = walk(child)
                if found:
                    return found
        return None

    try:
        return walk(_parse(pattern))
    except (re.error, RecursionError, IndexError, TypeError) as exc:
        return f"cannot read the pattern: {exc}"


def probe_units(pattern: str) -> List[str]:
    """Strings to repeat into hostile inputs: every literal run and character of the pattern."""
    runs: List[str] = []
    chars: Set[str] = set("a0 /-_.x")

    def walk(sub) -> None:
        current = ""
        for op, av in sub:
            if op == sre_parse.LITERAL:
                current += chr(av)
                chars.add(chr(av))
                continue
            if current:
                runs.append(current)
                current = ""
            if op == sre_parse.IN:
                for item_op, item_av in av:
                    if item_op == sre_parse.LITERAL:
                        chars.add(chr(item_av))
                    elif item_op == sre_parse.RANGE:
                        chars.update({chr(item_av[0]), chr(item_av[1])})
            for child in _body(op, av):
                walk(child)
        if current:
            runs.append(current)

    walk(_parse(pattern))
    units = sorted(set(runs), key=lambda u: (-len(u), u))[:20] + sorted(chars)
    pairs = [a + b for a in sorted(chars)[:8] for b in sorted(chars)[:8] if a != b]
    joined = ["".join(runs)] if len(runs) > 1 else []
    return list(dict.fromkeys(units + joined + pairs))[:120]


def backtracking_risk(patterns: List[str], size: int = MAX_SUBJECT, limit_ms: float = PROBE_MS) -> Optional[str]:
    """None when every pattern is quick on the hostile inputs, else why not."""
    if not patterns:
        return None
    jobs = [[pattern, probe_units(pattern)] for pattern in patterns]
    try:
        done = subprocess.run([sys.executable, "-I", "-S", "-c", _PROBE, str(size), str(limit_ms), str(PROBE_GROWTH),
                               str(PROBE_FLOOR_MS)],
                              input=json.dumps(jobs), capture_output=True, text=True,
                              timeout=PROBE_DEADLINE * len(patterns))
    except subprocess.TimeoutExpired:
        return f"a pattern did not finish on a {size // 1000} KB input (catastrophic backtracking)"
    except OSError as exc:
        return f"could not test the pattern: {exc}"
    try:
        result = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return "could not test the pattern"
    if result.get("slow"):
        grew = f", {result['growth']}x when the input doubled" if result.get("growth") else ""
        return (f"pattern {result['slow']!r} took {result['ms']} ms on a {size // 1000} KB input{grew} "
                f"(limit {limit_ms:g} ms, growth {PROBE_GROWTH:g}x)")
    return None


def check_pattern(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a regular expression")
    if len(value) > MAX_PATTERN:
        raise ValueError(f"{name} is longer than {MAX_PATTERN} characters")
    try:
        re.compile(value, re.M)
    except re.error as exc:
        raise ValueError(f"{name} does not compile: {exc}") from None
    shape = redos_shape(value)
    if shape:
        raise ValueError(f"{name} risks catastrophic backtracking: {shape}")
    return value


def validate_draft(data: Any, probe: bool = True) -> Dict[str, Any]:
    """A clean rule draft from model output, the command line or a rule file; ValueError says what is
    wrong. ``probe=False`` skips the child-process timing (rule files were probed when proposed)."""
    if not isinstance(data, dict):
        raise ValueError("rule must be an object")
    kind = data.get("kind")
    if kind not in RULE_KINDS:
        raise ValueError(f"rule kind must be one of {', '.join(RULE_KINDS)}")
    draft: Dict[str, Any] = {"kind": kind, "message": one_line(data.get("message"), MAX_MESSAGE),
                             "text": one_line(data.get("text"), MAX_TEXT)}
    if kind != "hook-check":
        draft["text"] = draft["text"] or draft["message"]
        if not draft["text"]:
            raise ValueError(f"a {kind} rule needs text")
        return draft
    tool = data.get("tool")
    if not isinstance(tool, str) or not _TOOL.fullmatch(tool):
        raise ValueError("tool must be a tool name such as Bash, Edit or Write, or *")
    if data.get("decision") not in DECISIONS:
        raise ValueError("decision must be ask or deny")
    if not draft["message"]:
        raise ValueError("a hook-check rule needs a message")
    draft.update(tool=tool, decision=data["decision"], pattern=check_pattern(data.get("pattern"), "pattern"))
    patterns = [draft["pattern"]]
    if data.get("unless") not in (None, ""):
        draft["unless"] = check_pattern(data.get("unless"), "unless")
        patterns.append(draft["unless"])
    if tool == "*":
        draft["warning"] = ("tool * matches every tool, but only on its command or file path, never on "
                            "file content; name the tool when you can")
    if probe:
        risk = backtracking_risk(patterns)
        if risk:
            raise ValueError(risk)
    return draft


def _today() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Rule:
    id: str
    lesson: str
    kind: str
    status: str = "proposed"
    tool: str = ""
    pattern: str = ""
    unless: str = ""
    decision: str = ""
    message: str = ""
    text: str = ""
    source: str = "manual"  # llm, manual or fallback (no usable draft: an instruction from the lesson)
    created: str = field(default_factory=_today)
    approved: str = ""
    sha: str = field(default="", compare=False)  # sha256 of the file it was read from (not written)

    def __post_init__(self) -> None:
        if not valid_id(self.id):
            raise ValueError(f"invalid rule id: {self.id}")
        if self.kind not in RULE_KINDS:
            raise ValueError(f"rule kind must be one of {', '.join(RULE_KINDS)}")
        if self.status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")

    @property
    def runs(self) -> bool:
        return self.status == "active" and self.kind == "hook-check"

    def summary(self) -> str:
        if self.kind == "hook-check":
            extra = f" unless /{self.unless}/" if self.unless else ""
            return f"{self.decision} {self.tool} /{self.pattern}/{extra}: {self.message}"
        return f"{self.kind}: {self.text}"

    def to_text(self) -> str:
        meta = {"id": self.id, "lesson": self.lesson, "kind": self.kind, "status": self.status}
        for key in ("tool", "pattern", "unless", "decision", "message", "text"):
            if getattr(self, key):
                meta[key] = getattr(self, key)
        meta.update(source=self.source, created=self.created, approved=self.approved or None)
        body = (f"Rule for lesson {self.lesson}: {self.summary()}\n\n"
                f"Approve: intern approve-rule {self.id}. Reject: intern reject {self.id}. "
                f"Turn off: intern disable-rule {self.id}.\n")
        return frontmatter.dumps(meta, body)

    @classmethod
    def from_text(cls, text: str) -> "Rule":
        meta, _ = frontmatter.loads(text)
        return cls(id=str(meta.get("id") or ""), lesson=str(meta.get("lesson") or ""),
                   kind=str(meta.get("kind") or ""), status=str(meta.get("status") or "proposed"),
                   **{key: str(meta.get(key) or "") for key in ("tool", "pattern", "unless", "decision", "message",
                                                                 "text", "source", "approved")},
                   created=str(meta.get("created") or _today()),
                   sha=hashlib.sha256(text.encode("utf-8")).hexdigest())

    def check(self) -> None:
        """Raise ValueError when an active hook check would be unsafe to run (hand edits included)."""
        if self.kind == "hook-check":
            validate_draft({"kind": self.kind, "tool": self.tool, "pattern": self.pattern, "unless": self.unless,
                            "decision": self.decision, "message": self.message}, probe=False)

    def cache_entry(self) -> Dict[str, Any]:
        return {"id": self.id, "lesson": self.lesson, "tool": self.tool, "pattern": self.pattern,
                "unless": self.unless, "decision": self.decision, "message": self.message, "sha": self.sha}


class RuleBook:
    """The rules folder of the global store."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.dir = home / "rules"
        self.broken: List[str] = []  # rule files that failed to load, filled by all()

    def _path(self, rule_id: str) -> Path:
        if not valid_id(rule_id):
            raise ValueError(f"invalid rule id: {rule_id}")
        return self.dir / f"{rule_id}.md"

    def all(self) -> List[Rule]:
        self.broken = []
        if not self.dir.exists():
            return []
        out = []
        for path in sorted(self.dir.glob("R-*.md")):
            try:
                rule = Rule.from_text(path.read_text(encoding="utf-8"))
                if rule.id != path.stem:
                    raise ValueError(f"holds id {rule.id}")
                if rule.status == "active":
                    rule.check()
            except (OSError, ValueError) as exc:
                print(f"intern: broken rule file rules/{path.name}: {exc}", file=sys.stderr)
                self.broken.append(path.stem)
                continue
            out.append(rule)
        return out

    def get(self, rule_id: str) -> Optional[Rule]:
        path = self._path(rule_id)
        if not path.exists():
            return None
        rule = Rule.from_text(path.read_text(encoding="utf-8"))
        if rule.id != rule_id:
            raise ValueError(f"{path.name} holds id {rule.id}")
        return rule

    def for_lesson(self, lesson_id: str) -> List[Rule]:
        return [rule for rule in self.all() if rule.lesson == lesson_id]

    def unused_id(self) -> str:
        while True:
            candidate = new_id()
            if not self._path(candidate).exists():
                return candidate

    def save(self, rule: Rule) -> Path:
        path = self._path(rule.id)
        private_dir(self.home)
        private_dir(self.dir)
        text = rule.to_text()
        write_stamped(path, text, 0.0)
        rule.sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.refresh_cache()
        return path

    def refresh_cache(self) -> Dict[str, Any]:
        """Write ``rules.cache`` (see guard.py) and return what it holds: the active hook checks, and the
        ids of rule files that would not load (the guard asks while any exist)."""
        stamp = max_mtime(self.dir, ".md")  # before reading: a change during the read stays visible
        rules = self.all()
        data = {"rules": [rule.cache_entry() for rule in rules if rule.runs], "broken": list(self.broken),
                "active": {rule.id: rule.sha for rule in rules if rule.status == "active"}}
        if self.dir.exists():
            write_stamped(self.home / CACHE, json.dumps(data, ensure_ascii=False), stamp)
        return data
