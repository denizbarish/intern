"""A lesson: what went wrong, what to do instead, and where that applies.

On disk a lesson is ``lessons/<id>.md``: frontmatter (see frontmatter.py) for the fields tools read, and a
markdown body for people. The body is generated from the fields and parsed back by its labels, so a user
can edit either the frontmatter or the text and the lesson stays one file.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

from . import frontmatter

KINDS = ("soft", "rule-proposed", "rule")
SOURCES = ("user-correction", "implicit-correction", "papercut", "review-finding", "deferred", "manual")
_TEXT_FIELDS = (("context", "Context"), ("did", "Did"), ("instead", "Instead"), ("why", "Why"))
_EXAMPLES = (("do", "Do"), ("dont", "Don't"))
_ID = re.compile(r"L-[0-9a-f]{6,32}")


def new_id() -> str:
    return "L-" + os.urandom(3).hex()


def valid_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


@dataclass
class Scope:
    project: str = "*"
    tools: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    intents: list = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"project": self.project, "tools": self.tools, "paths": self.paths, "intents": self.intents}

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "Scope":
        data = data or {}
        return cls(project=str(data.get("project") or "*"), tools=list(data.get("tools") or []),
                   paths=list(data.get("paths") or []), intents=list(data.get("intents") or []))


@dataclass
class Lesson:
    id: str
    title: str
    kind: str = "soft"
    source: list = field(default_factory=lambda: ["manual"])
    scope: Scope = field(default_factory=Scope)
    evidence: list = field(default_factory=list)
    created: str = field(default_factory=lambda: date.today().isoformat())
    refreshed: str = ""
    exposures: int = 0
    violations: int = 0
    untrusted: bool = False  # born in a turn that read outside content (spec K7): never recalled
    category: str = ""  # security, data-loss, outbound, deploy or another word; lowers the promotion bar
    notes: str = ""  # free text before the first label, kept as written
    context: str = ""
    did: str = ""
    instead: str = ""
    why: str = ""
    do: str = ""
    dont: str = ""

    def __post_init__(self) -> None:
        if not valid_id(self.id):
            raise ValueError(f"invalid lesson id: {self.id}")
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        unknown = [s for s in self.source if s not in SOURCES]
        if unknown:
            raise ValueError(f"unknown source: {', '.join(unknown)}")
        if not self.title.strip():
            raise ValueError("title is required")
        self.refreshed = self.refreshed or self.created

    def body(self) -> str:
        # Continuation lines are indented, so a value line such as "Do: x" never reads as a new label.
        def block(prefix: str, value: str) -> str:
            first, *rest = value.strip().split("\n")
            return "\n".join([f"{prefix} {first}"] + [f"  {line}" if line else "" for line in rest])

        parts = [block(f"**{label}:**", getattr(self, name)) for name, label in _TEXT_FIELDS
                 if getattr(self, name).strip()]
        examples = [block(f"{label}:", getattr(self, name)) for name, label in _EXAMPLES
                    if getattr(self, name).strip()]
        sections = [s for s in (self.notes.strip(), "\n".join(parts), "\n".join(examples)) if s]
        return "\n\n".join(sections) + "\n" if sections else ""

    def to_text(self) -> str:
        meta = {
            "id": self.id, "title": self.title, "kind": self.kind, "source": self.source,
            "scope": self.scope.to_dict(), "evidence": self.evidence, "created": self.created,
            "refreshed": self.refreshed, "stats": {"exposures": self.exposures, "violations": self.violations},
        }
        if self.untrusted:
            meta["untrusted"] = True
        if self.category:
            meta["category"] = self.category
        return frontmatter.dumps(meta, self.body())

    @classmethod
    def from_text(cls, text: str) -> "Lesson":
        meta, body = frontmatter.loads(text)
        stats = meta.get("stats") if meta.get("stats") is not None else {}
        source = meta.get("source") if meta.get("source") is not None else ["manual"]
        if isinstance(source, str):
            source = [source]
        for key, value, kind in (("stats", stats, dict), ("source", source, list),
                                 ("scope", meta.get("scope") if meta.get("scope") is not None else {}, dict),
                                 ("evidence", meta.get("evidence") if meta.get("evidence") is not None else [], list)):
            if not isinstance(value, kind):
                raise ValueError(f"{key} must be a {'map' if kind is dict else 'list'}")
        for key in ("tools", "paths", "intents"):
            if not isinstance((meta.get("scope") or {}).get(key) or [], list):
                raise ValueError(f"scope.{key} must be a list")
        try:
            exposures, violations = int(stats.get("exposures") or 0), int(stats.get("violations") or 0)
        except (TypeError, ValueError):
            raise ValueError("stats must hold whole numbers") from None
        lesson = cls(
            id=str(meta.get("id", "")), title=str(meta.get("title") or ""), kind=str(meta.get("kind") or "soft"),
            source=[str(item) for item in source], scope=Scope.from_dict(meta.get("scope")),
            evidence=list(meta.get("evidence") or []), created=str(meta.get("created") or date.today().isoformat()),
            refreshed=str(meta.get("refreshed") or ""), exposures=exposures, violations=violations,
            untrusted=meta.get("untrusted") is True, category=str(meta.get("category") or ""),
        )
        for name, value in _parse_body(body).items():
            setattr(lesson, name, value)
        return lesson


def _parse_body(body: str) -> dict[str, str]:
    """Read the labelled sections back.

    A label starts at column 0 and owns every line up to the next label; its continuation lines lose up
    to two spaces of indent. Labels are case sensitive, so prose like "do: this" is not a label. Text
    before the first label is kept as ``notes``. A label written twice keeps both parts.
    """
    labels = {label: name for name, label in _TEXT_FIELDS + _EXAMPLES}
    start = re.compile(r"(?:\*\*(Context|Did|Instead|Why):\*\*|(Do|Don't):)(?: (.*))?")
    found: dict[str, list] = {}
    current = "notes"
    for line in body.splitlines():
        match = start.fullmatch(line)
        if match:
            current = labels[match.group(1) or match.group(2)]
            if current in found:
                found[current].append("")
            found.setdefault(current, []).append(match.group(3) or "")
        else:
            found.setdefault(current, []).append(line[2:] if line.startswith("  ") and current != "notes" else line)
    return {name: "\n".join(lines).strip() for name, lines in found.items() if "\n".join(lines).strip()}
