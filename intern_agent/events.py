"""The event log: raw signals that lessons are distilled from.

``events.jsonl`` is append-only: one JSON object per line, written with a single ``write`` on a file
opened with O_APPEND, so hooks running in parallel sessions do not interleave lines. Text fields are
masked (redact.py) and capped before they reach the disk.
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .redact import redact

GATES = ("user-correction", "implicit-correction", "papercut", "review-finding", "deferred", "manual", "removed")
TEXT_FIELDS = ("excerpt", "agent_action", "correction", "note")
MAX_TEXT = 500


def new_id() -> str:
    return "E-" + secrets.token_hex(5)


def append(path: Path, gate: str, **fields: Any) -> dict[str, Any]:
    if gate not in GATES:
        raise ValueError(f"gate must be one of {', '.join(GATES)}")
    event: dict[str, Any] = {"id": new_id(), "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "gate": gate}
    for key, value in fields.items():
        if value is None or value == "" or value == []:
            continue
        if key in TEXT_FIELDS:
            # Cut before masking: hooks pass whole tool outputs, and masking cost grows with length. The
            # margin keeps a secret that straddles the cut from surviving half-masked.
            value = redact(str(value)[: MAX_TEXT * 4])[:MAX_TEXT]
        event[key] = value
    line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
    return event


def read(path: Path, gate: Optional[str] = None) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a torn last line after a crash; the rest of the log is still good
            if gate is None or event.get("gate") == gate:
                yield event
