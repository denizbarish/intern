"""Frontmatter that stays valid YAML without a YAML parser.

Every key sits on one line as ``key: <JSON value>``. JSON is a subset of YAML 1.2, so any YAML tool can
read the file, and the standard library ``json`` module can read and write it. Nested maps and lists are
written inline (``scope: {"tools": ["Bash"]}``), which keeps one lesson field per line and diffs small.
"""
from __future__ import annotations

import json
import re
from typing import Any

FENCE = "---"
_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):\s?(.*)$")


class FrontmatterError(ValueError):
    pass


def dumps(meta: dict[str, Any], body: str) -> str:
    lines = [FENCE]
    for key, value in meta.items():
        if not _KEY.match(f"{key}:"):
            raise FrontmatterError(f"invalid key: {key!r}")
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append(FENCE)
    text = "\n".join(lines) + "\n"
    if body:
        text += body if body.endswith("\n") else body + "\n"
    return text


def loads(text: str) -> tuple[dict[str, Any], str]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != FENCE:
        raise FrontmatterError("missing opening ---")
    meta: dict[str, Any] = {}
    for number, line in enumerate(lines[1:], start=2):
        if line.strip() == FENCE:
            return meta, "\n".join(lines[number:])
        if not line.strip():
            continue
        match = _KEY.match(line)
        if not match:
            raise FrontmatterError(f"line {number}: expected 'key: value'")
        key, raw = match.groups()
        try:
            meta[key] = json.loads(raw) if raw.strip() else None
        except ValueError:
            # Hand-edited files may hold a bare word (kind: soft); keep it as a string.
            meta[key] = raw.strip()
    raise FrontmatterError("missing closing ---")
