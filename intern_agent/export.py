"""``intern export --agents-md``: a managed block for AGENTS.md or CLAUDE.md (spec 7.1).

For agents without hooks: the active rules (a hook-check rule as the sentence it would show, an
instruction rule as its line) and the most exposed soft lessons. The block sits between
``<!-- intern:begin -->`` and ``<!-- intern:end -->``; ``write`` replaces only that block, or appends it
when the file has none, atomically, so running it twice changes nothing. ``write`` refuses a symlink
(it would write through to whatever the link points at), and a file whose markers are not exactly one
begin and one end in that order (it cannot tell which part is intern's).
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List

from .counters import Counts
from .fsutil import atomic_write
from .rules import RuleBook
from .store import Store, all_lessons

BEGIN, END = "<!-- intern:begin -->", "<!-- intern:end -->"
SOFT_LIMIT = 10
_BLOCK = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
_BREAKS = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")


def _line(text: str) -> str:
    # One line, and no "<!--" so lesson text can never end the managed block early.
    return " ".join(_BREAKS.sub(" ", text).split()).replace("<!--", "<! --").replace("-->", "-- >")


def block(stores: List[Store], book: RuleBook, counts: Dict[str, Counts]) -> str:
    rules = [rule for rule in book.all() if rule.status == "active" and rule.kind in ("hook-check", "instruction")]
    soft = [lesson for _, lesson in all_lessons(stores)
            if lesson.kind in ("soft", "rule-proposed") and not lesson.untrusted]
    soft.sort(key=lambda l: (-(counts.get(l.id) or Counts()).exposures, l.id))
    lines = [BEGIN, "## Lessons from intern", ""]
    if rules:
        lines += ["Rules:"]
        for rule in rules:
            text = rule.message if rule.kind == "hook-check" else rule.text
            lines.append(f"- {_line(text)} ({rule.id})")
        lines.append("")
    if soft[:SOFT_LIMIT]:
        lines += ["Lessons:"]
        for lesson in soft[:SOFT_LIMIT]:
            instead = f" Instead: {_line(lesson.instead)}" if lesson.instead else ""
            lines.append(f"- {_line(lesson.title)}.{instead} ({lesson.id})")
        lines.append("")
    if not rules and not soft:
        lines += ["No rules or lessons yet.", ""]
    lines.append(END)
    return "\n".join(lines) + "\n"


def write(path: Path, text: str) -> bool:
    """Put ``text`` (a whole block) into ``path``; False when the file already held it. ValueError when
    the path is a symlink or the file's markers are broken."""
    import stat

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{path} is a symlink; point --write at the real file")
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path} is not a regular file")
    old = ""
    if info is not None:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            old = handle.read()
    begins, ends = old.count(BEGIN), old.count(END)
    if (begins, ends) != (0, 0) and ((begins, ends) != (1, 1) or old.index(BEGIN) > old.index(END)):
        raise ValueError(f"{path} has {begins} begin and {ends} end markers; fix the intern block by hand")
    if begins:
        new = _BLOCK.sub(lambda _: text.rstrip("\n"), old, count=1)
    else:
        new = old + ("\n" if old and not old.endswith("\n") else "") + ("\n" if old else "") + text
    if new == old:
        return False
    mode = info.st_mode & 0o777 if info is not None else 0o644  # a shared file, not an intern secret
    atomic_write(path, new)
    os.chmod(path, mode, **({"follow_symlinks": False} if os.chmod in os.supports_follow_symlinks else {}))
    return True
