"""``intern import-review``: findings from a reviewer's report, one ``review-finding`` event each.

A finding line has four fields separated by ``|``: ``file:line | severity | finding | fix``. The line
number and the fix may be left out; a leading list marker (``-``, ``*``, ``1.``), backticks around the
file and the outer pipes of a markdown table row are allowed; backticks are removed. A location that is
not a path (no ``/`` and no file extension, such as ``auth flow``) gives ``file: null`` and goes at the
front of the finding text. Header and separator rows of a table,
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
    location = parts[0].replace("`", "").strip("*").strip()
    match = _LOCATION.match(location)
    if not match or not parts[2]:
        raise ValueError("not a finding line")
    place = match.group("file").strip()
    # "file" only when the location looks like a path (a folder or an extension); "auth flow" is not one
    is_path = "/" in place or bool(re.search(r"\.[A-Za-z0-9]{1,10}$", place))
    text = parts[2].replace("`", "")
    finding = {"file": place if is_path else None, "severity": capture.severity(parts[1].replace("`", "").strip("*")),
               "finding": text if is_path else f"{place}: {text}"}
    if match.group("line") and is_path:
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


def key(finding: Dict[str, Any]) -> str:
    """sha of (file, line, finding): the same finding imported twice is recorded once."""
    import hashlib
    import json

    from . import events

    # masked and capped like the stored event, so a fresh finding and its stored copy give the same key
    parts = [str(events.clean(str(finding.get(name) or ""))) for name in ("file", "line", "finding")]
    parts[2] = " ".join(parts[2].split())
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def recorded_keys(events_path: Any) -> set:
    from . import events

    return {key(row) for row in events.read(events_path) if isinstance(row, dict) and row.get("gate") == "review-finding"}
