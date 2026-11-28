"""The event log: raw signals that lessons are distilled from.

``events.jsonl`` is append-only: one JSON object per line, written with a single ``write`` on a file
opened with O_APPEND, so hooks running in parallel sessions do not interleave lines. Every text value is
masked (redact.py) and capped before it reaches the disk, whichever gate wrote it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Tuple

from .fsutil import append_line
from .redact import redact

GATES = ("user-correction", "implicit-correction", "papercut", "review-finding", "deferred", "manual", "removed",
         "retired", "restored")
MAX_TEXT = 500
MAX_ITEM = 300
MAX_ITEMS = 20


def new_id() -> str:
    return "E-" + os.urandom(5).hex()


def _text(value: str, limit: int) -> str:
    # Cut before masking: hooks pass whole tool outputs, and masking cost grows with length. The margin
    # keeps a secret that straddles the cut from surviving half-masked.
    return redact(value[: limit * 4])[:limit]


def clean(value: Any, limit: int = MAX_TEXT) -> Any:
    """Mask and cap strings anywhere in a value: top level, lists and nested maps."""
    if isinstance(value, str):
        return _text(value, limit)
    if isinstance(value, list):
        return [clean(item, MAX_ITEM) for item in value[:MAX_ITEMS]]
    if isinstance(value, dict):
        return {str(key)[:64]: clean(item, limit) for key, item in list(value.items())[:MAX_ITEMS]}
    return value


def append(path: Path, gate: str, **fields: Any) -> dict[str, Any]:
    if gate not in GATES:
        raise ValueError(f"gate must be one of {', '.join(GATES)}")
    event: dict[str, Any] = {"id": new_id(), "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                             "gate": gate}
    for key, value in fields.items():
        if value is None or value == "" or value == [] or key in event:
            continue
        event[key] = clean(value)
    append_line(path, event)
    return event


def read(path: Path, gate: Optional[str] = None) -> Iterator[dict[str, Any]]:
    for event, _ in read_from(path, 0):
        if gate is None or event.get("gate") == gate:
            yield event


def read_from(path: Path, offset: int) -> Iterator[Tuple[dict[str, Any], int]]:
    """Events after byte ``offset``, each with the offset just past its line.

    A log shorter than ``offset`` was replaced; it is read from the start. A last line without a newline
    is still being written (or torn by a crash) and is left for the next reader.
    """
    if not path.exists():
        return
    with path.open("rb") as handle:
        handle.seek(0, 2)
        if handle.tell() < offset:
            offset = 0
        handle.seek(offset)
        position = offset
        for raw in handle:
            if not raw.endswith(b"\n"):
                return
            position += len(raw)
            try:
                event = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event, position
