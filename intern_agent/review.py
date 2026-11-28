"""``intern import-review``: findings from a reviewer's report, one ``review-finding`` event each.

A finding line has four fields separated by ``|``: ``file:line | severity | finding | fix``. The line
number and the fix may be left out; a leading list marker (``-``, ``*``, ``1.``), backticks around the
file and the outer pipes of a markdown table row are allowed. Header and separator rows of a table,
and every other line, are skipped. Severity is one of capture.SEVERITIES, or a Turkish or common alias.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from . import capture

_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_LOCATION = re.compile(r"^(?P<file>[^\s:|][^|]*?)(?::(?P<line>\d+)(?:[-:]\d+)?)?$")
_HEADER = {"file", "dosya", "dosya:satır", "file:line", "location", "konum"}


def parse_line(line: str) -> Dict[str, Any]:
    """A finding from one line; ValueError when the line is not a finding."""
    text = _MARKER.sub("", line.strip())
    if text.startswith("|"):
        text = text.strip().strip("|")
    parts = [part.strip() for part in text.split("|")]
    if len(parts) not in (3, 4):
        raise ValueError("not a finding line")
    if all(set(part) <= set("-: ") for part in parts) or parts[0].strip("`*").lower() in _HEADER:
        raise ValueError("table header")
    location = parts[0].strip("`*").strip()
    match = _LOCATION.match(location)
    if not match or not parts[2]:
        raise ValueError("not a finding line")
    finding = {"file": match.group("file").strip(), "severity": capture.severity(parts[1].strip("`*")),
               "finding": parts[2]}
    if match.group("line"):
        finding["line"] = match.group("line")
    if len(parts) == 4 and parts[3]:
        finding["fix"] = parts[3]
    return finding


def parse(text: str) -> Tuple[List[Dict[str, Any]], int]:
    """Findings in ``text`` and how many lines with ``|`` were skipped."""
    found, skipped = [], 0
    for line in text.splitlines():
        if "|" not in line:
            continue
        try:
            found.append(parse_line(line))
        except ValueError:
            skipped += 1
    return found, skipped
