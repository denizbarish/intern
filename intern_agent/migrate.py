"""``intern import --from-markdown``: lessons you already wrote down, in markdown (spec 12).

Two shapes are read:

- **Memory files** with frontmatter (``name``, ``description``, and ``type`` or ``metadata.type``). Only
  ``feedback``, ``lesson``, ``rule`` and ``papercut`` files are lessons; ``user``, ``project``,
  ``reference`` and other types are skipped.
- **Free markdown** with ``**Why:**`` or ``**How to apply:**`` labels. A file with neither is skipped,
  so an index or a plain note is never taken for a lesson.

The title is ``name`` (else the first heading, else the first line), the context is ``description``,
``why`` is the Why text and ``instead`` the How to apply text (else the body's first paragraph). By
default each file becomes a ``manual`` event that the next ``intern distill`` turns into a lesson
(an LLM call); ``--direct`` writes the lesson at once with the fields mapped as above. A file already
imported (same content) or, with ``--direct``, a title an existing lesson already has, is skipped.
Run from inside an agent session, imported lessons are untrusted until ``intern approve``.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LESSON_TYPES = {"feedback", "lesson", "rule", "papercut"}
MAX_FILES = 1000
MAX_BYTES = 256 * 1024
_LABEL = re.compile(r"^\s*\*\*(why|how to apply)\s*:\s*\*\*\s*:?\s*", re.I | re.M)
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.M)


@dataclass
class Note:
    path: Path
    sha: str
    title: str = ""
    context: str = ""
    instead: str = ""
    why: str = ""
    body: str = ""
    skip: str = ""  # why it is not a lesson; "" when it is
    meta: Dict[str, str] = field(default_factory=dict)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Flat ``key: value`` pairs (one level of nesting, as ``parent.key``) and the body after them."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}, text
    meta: Dict[str, str] = {}
    parent = ""
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        if line[:1] in (" ", "\t"):
            if parent:
                meta[f"{parent}.{key.strip()}"] = _unquote(value)
            continue
        key = key.strip()
        if value.strip():
            meta[key], parent = _unquote(value), ""
        else:
            parent = key
    return meta, "\n".join(lines[end + 1:])


def _one_line(text: str) -> str:
    return " ".join(text.split())


def read_note(path: Path) -> Note:
    raw = path.read_bytes()[:MAX_BYTES]
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    note = Note(path=path, sha=hashlib.sha256(raw).hexdigest()[:16])
    meta, body = frontmatter(text)
    note.meta = meta
    kind = (meta.get("type") or meta.get("metadata.type") or "").strip().lower()
    labels = list(_LABEL.finditer(body))
    if meta and kind and kind not in LESSON_TYPES:
        note.skip = f"type {kind}"
        return note
    if not meta.get("name") and not labels:
        note.skip = "no frontmatter name and no Why or How to apply label"
        return note
    head = body[: labels[0].start()] if labels else body
    for index, match in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(body)
        value = _one_line(body[match.end():end])
        if match.group(1).lower() == "why":
            note.why = note.why or value
        else:
            note.instead = note.instead or value
    heading = _HEADING.search(head)
    paragraphs = [_one_line(p) for p in _HEADING.sub("", head).split("\n\n") if _one_line(p)]
    note.body = paragraphs[0] if paragraphs else ""
    note.title = _one_line(meta.get("name") or (heading.group(1) if heading else "") or note.body)[:120]
    note.context = _one_line(meta.get("description") or "")
    note.instead = note.instead or note.body or note.context
    if not note.title or not note.instead:
        note.skip = "no title or nothing to do instead"
    return note


def find_files(target: Path) -> List[Path]:
    if target.is_file():
        return [target]
    if not target.is_dir():
        raise ValueError(f"{target}: no such file or folder")
    return sorted(p for p in target.rglob("*.md") if p.is_file())[:MAX_FILES]


def imported_shas(events_path: Path) -> set:
    from . import events

    return {str(e.get("import_sha")) for e in events.read(events_path) if e.get("import_sha")}


def plan(target: Path, events_path: Path, titles: Optional[Dict[str, str]] = None) -> List[Note]:
    """Every file under ``target`` read as a note, with ``skip`` set for the ones not to import.
    ``titles`` (normalized title -> lesson id) marks notes whose title a lesson already has."""
    seen = imported_shas(events_path)
    notes = []
    for path in find_files(target):
        try:
            note = read_note(path)
        except OSError as exc:
            note = Note(path=path, sha="", skip=f"unreadable: {exc}")
        if not note.skip and note.sha in seen:
            note.skip = "already imported"
        if not note.skip and titles is not None and _norm(note.title) in titles:
            note.skip = f"same title as {titles[_norm(note.title)]}"
        seen.add(note.sha)
        notes.append(note)
    return notes


def _norm(title: str) -> str:
    return " ".join(title.lower().split())


def event_fields(note: Note, source: str) -> Dict[str, Any]:
    """Fields for the ``manual`` event a note becomes. It holds no ``instead``, so distill sends it to
    the LLM rather than writing it as it is; with ``--direct`` the lesson names the event as evidence,
    which keeps distill from reading it again."""
    fields: Dict[str, Any] = {"title": note.title, "import_sha": note.sha, "import_source": source,
                              "imported_from": note.path.name}
    text = " ".join(part for part in (note.body, f"Why: {note.why}" if note.why else "",
                                      f"How to apply: {note.instead}" if note.instead != note.body else "") if part)
    fields["note"] = text or note.title
    if note.context:
        fields["context"] = note.context
    return fields
