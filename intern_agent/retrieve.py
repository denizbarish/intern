"""Pick the few lessons that apply to the work at hand.

score = scope match x BM25 text match x time weight (spec 7.2). Scope is the strong signal: a path glob
that matches a file in play, the tool about to run, an intent word in the prompt. Text similarity alone
can still bring a lesson in, but only when the work names at least ``recall.min_title_overlap`` of the
words in the lesson's title (BM25 ranks, but its raw scores depend on how many lessons there are, so it
cannot also be the gate). A lesson scoped to a project is left out in any other project. A lesson
scoped to paths is left out when the work names files and none match; when the work names no files at
all, it needs a tool or intent match to come in (its text alone is not enough).

Recall runs inside hooks on every prompt and tool call, so it reads files and nothing else: no writes,
no subprocesses. Lessons born from outside content (``untrusted``) are never returned.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .lesson import Lesson
from .textsim import BM25, tokens

POINTS = {"path": 3.0, "tool": 2.0, "intent": 1.5, "project": 0.5}
HEADER = "intern: lessons from past corrections that apply here. Follow them unless the user says otherwise."

# Words that tag a request with an intent. Matched after tokenizing (folded, cut to five letters), so
# inflected forms count: "deploy'dan", "migration'ı", "ekranı".
INTENT_WORDS: Dict[str, Sequence[str]] = {
    "deploy": ("deploy", "release", "publish", "ship", "production", "prod", "yayin", "yayinla", "canli",
               "push", "merge"),
    "git": ("git", "commit", "branch", "rebase", "push", "merge", "pull", "stash", "cherry"),
    "migration": ("migration", "migrate", "schema", "sema", "veritabani", "database", "db", "tablo", "table",
                  "column", "kolon", "prisma", "alembic"),
    "ui": ("ui", "ux", "ekran", "screen", "button", "buton", "sayfa", "page", "component", "bilesen", "tasarim",
           "design", "css", "layout", "modal", "form", "tailwind"),
    "test": ("test", "tests", "unittest", "pytest", "jest", "vitest", "spec"),
    "security": ("auth", "secret", "token", "password", "sifre", "guvenlik", "security", "permission", "yetki"),
    "docs": ("doc", "docs", "readme", "dokuman", "documentation", "changelog"),
}
_INTENT_INDEX: Dict[str, Set[str]] = {}
for _tag, _words in INTENT_WORDS.items():
    for _word in _words:
        for _token in tokens(_word):
            _INTENT_INDEX.setdefault(_token, set()).add(_tag)

_FILE_NAME = re.compile(r"[\w-][\w.-]*\.[A-Za-z0-9]{1,8}")
_TRIM = "\"'`()[]{}<>,;:!?"
MAX_QUERY = 20000  # characters of prompt and tool input considered; keeps every hook call linear and quick
_PATH_KEYS = ("file_path", "path", "notebook_path")


@dataclass
class Query:
    prompt: str = ""
    cwd: str = "."
    tool: Optional[str] = None
    tool_input: Any = None
    files: List[str] = field(default_factory=list)
    project: Optional[str] = None


@dataclass
class Hit:
    store: str
    lesson: Lesson
    score: float


@dataclass
class Recall:
    hits: List[Hit] = field(default_factory=list)
    suspect: List[str] = field(default_factory=list)
    text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"lessons": [{"id": h.lesson.id, "store": h.store, "title": h.lesson.title,
                             "instead": h.lesson.instead, "do": h.lesson.do, "dont": h.lesson.dont,
                             "score": round(h.score, 3)} for h in self.hits],
                "suspect": self.suspect, "text": self.text}


def intents_of(text: str) -> Set[str]:
    found: Set[str] = set()
    for token in tokens(text):
        found |= _INTENT_INDEX.get(token, set())
    return found


def _tool_text(tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        return " ".join(str(v) for v in tool_input.values() if isinstance(v, (str, int, float)))
    return str(tool_input or "")


def query_paths(query: Query) -> List[str]:
    """File paths the work touches, relative to ``cwd`` when they sit under it."""
    raw = list(query.files)
    if isinstance(query.tool_input, dict):
        raw += [str(query.tool_input[k]) for k in _PATH_KEYS if query.tool_input.get(k)]
    # Word by word rather than one regex over the text: a pattern that finds paths in free text
    # backtracks badly on long dotted runs, and this runs on every prompt.
    for word in (query.prompt[:MAX_QUERY] + " " + _tool_text(query.tool_input)[:MAX_QUERY]).split():
        word = word.strip(_TRIM).rstrip(".")
        if 2 < len(word) <= 300 and ("/" in word.strip("/") or _FILE_NAME.fullmatch(word)) and "://" not in word:
            raw.append(word)
    base = Path(query.cwd)
    out: List[str] = []
    for item in raw:
        path = Path(item)
        if path.is_absolute():
            try:
                item = str(path.relative_to(base))
            except ValueError:
                item = str(path)
        item = item[2:] if item.startswith("./") else item
        if item and item not in out:
            out.append(item)
    return out


def path_matches(pattern: str, paths: Iterable[str]) -> bool:
    # fnmatch's "*" already crosses "/", so "src/**/*.ts" needs one variant for files directly in src/.
    variants = {pattern, pattern.replace("**/", "")}
    return any(fnmatchcase(path, variant) for path in paths for variant in variants)


def tool_matches(scope_tools: Iterable[str], tool: Optional[str], tool_input: Any) -> bool:
    """``Bash`` matches the tool; ``Bash:git push`` also needs the command to contain ``git push``."""
    if not tool:
        return False
    text = " ".join(_tool_text(tool_input).lower().split())
    for entry in scope_tools:
        name, _, needle = str(entry).partition(":")
        if name.strip() == tool and (not needle.strip() or " ".join(needle.lower().split()) in text):
            return True
    return False


def time_weight(refreshed: str, half_life_days: float, today: Optional[date] = None) -> float:
    try:
        age = ((today or date.today()) - date.fromisoformat(refreshed[:10])).days
    except ValueError:
        return 1.0
    return 0.5 ** (max(age, 0) / half_life_days) if half_life_days > 0 else 1.0


def cite_ok(cite: str, cwd: str) -> bool:
    """``path:line`` still exists: the file is there and has at least that many lines."""
    path_text, _, line_text = str(cite).rpartition(":")
    if not path_text or not line_text.isdigit():
        path_text, line_text = str(cite), ""
    path = Path(path_text) if Path(path_text).is_absolute() else Path(cwd) / path_text
    try:
        if not path.is_file():
            return False
        if not line_text:
            return True
        with path.open("rb") as handle:
            return sum(1 for _ in handle) >= int(line_text)
    except OSError:
        return False


def scope_points(lesson: Lesson, query: Query, paths: List[str], wanted: Set[str]) -> Optional[float]:
    """Points for each scope field that matches, or None when the scope rules the lesson out."""
    scope, points = lesson.scope, 0.0
    if scope.project not in ("", "*"):
        if scope.project != query.project:
            return None
        points += POINTS["project"]
    other = 0.0
    if scope.tools and tool_matches(scope.tools, query.tool, query.tool_input):
        other += POINTS["tool"]
    if wanted & set(scope.intents):
        other += POINTS["intent"]
    if scope.paths:
        if not paths:
            return points + other if other else None
        if not any(path_matches(pattern, paths) for pattern in scope.paths):
            return None
        points += POINTS["path"]
    return points + other


def title_overlap(lesson: Lesson, query_tokens: Set[str]) -> float:
    title = set(tokens(lesson.title))
    return len(title & query_tokens) / len(title) if title else 0.0


def search_text(lesson: Lesson) -> str:
    return " ".join([lesson.title, lesson.body(), " ".join(lesson.scope.intents)])


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())


def render(lesson: Lesson) -> str:
    """One lesson as context text. Only the first line starts at column 0; every value is flattened or
    indented, so lesson text (hand edited, or drafted from session text) cannot forge another lesson."""
    lines = [f"- [{lesson.id}] {_line(lesson.title)}"]
    for label, value, multiline in (("Instead", lesson.instead, False), ("Do", lesson.do, True),
                                    ("Don't", lesson.dont, True)):
        if not value.strip():
            continue
        parts = [_line(part) for part in value.splitlines()] if multiline else [_line(value)]
        lines.append(f"  {label}: " + "\n    ".join(part for part in parts if part))
    return "\n".join(lines)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


def recall(lessons: Sequence[Tuple[str, Lesson]], query: Query, settings: Dict[str, Dict[str, Any]],
           tool_only: bool = False, skip: Iterable[str] = (), today: Optional[date] = None) -> Recall:
    """Rank ``lessons`` (store name, lesson) for ``query``; ``skip`` holds ids already shown this session."""
    limits, half_life = settings["recall"], float(settings["decay"]["half_life_days"])
    skipped = set(skip)
    pool = [(store, lesson) for store, lesson in lessons if not lesson.untrusted and lesson.id not in skipped]
    if not pool:
        return Recall()
    paths = query_paths(query)
    query_text = " ".join([query.prompt[:MAX_QUERY], query.tool or "", _tool_text(query.tool_input)[:MAX_QUERY],
                           " ".join(paths)])
    wanted = intents_of(query_text)
    text_scores = BM25([search_text(lesson) for _, lesson in pool]).scores(query_text)
    query_tokens = set(tokens(query_text))
    min_overlap = float(limits["min_title_overlap"])

    ranked: List[Hit] = []
    for (store, lesson), text_score in zip(pool, text_scores):
        if tool_only and not tool_matches(lesson.scope.tools, query.tool, query.tool_input):
            continue
        points = scope_points(lesson, query, paths, wanted)
        if points is None or (points == 0 and title_overlap(lesson, query_tokens) < min_overlap):
            continue
        score = (1 + points) * (1 + text_score) * time_weight(lesson.refreshed, half_life, today)
        ranked.append(Hit(store, lesson, score))
    ranked.sort(key=lambda hit: (-hit.score, hit.lesson.id))

    result = Recall()
    budget, used, blocks = int(limits["token_budget"]), estimate_tokens(HEADER), []
    for hit in ranked:
        if len(result.hits) >= int(limits["max_lessons"]):
            break
        cites = [e["cite"] for e in hit.lesson.evidence if isinstance(e, dict) and e.get("cite")]
        if any(not cite_ok(cite, query.cwd) for cite in cites):
            result.suspect.append(hit.lesson.id)
            continue
        block = render(hit.lesson)
        cost = estimate_tokens("\n" + block)
        if used + cost > budget:
            continue  # a shorter lesson further down may still fit
        used += cost
        blocks.append(block)
        result.hits.append(hit)
    if blocks:
        result.text = "\n".join([HEADER] + blocks)
    return result
