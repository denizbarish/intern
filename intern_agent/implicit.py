"""Implicit corrections and repeated failures, from signals the agent cannot fake by talking (spec 6).

Stop hook (``scan``) reads the session's own transcript (transcript.session_transcript checks it) from
where the previous Stop of this session stopped reading, at most ``SCAN_LIMIT`` bytes back from the end,
in one forward pass. It does not stop at the last human message: a rejected permission prompt interrupts
the turn, and Claude Code does not run Stop after an interrupt, so the next Stop must still see it.
It finds:

- **Rejected tool calls.** A ``tool_result`` with ``is_error`` whose text starts with Claude Code's
  rejection sentence ("The user doesn't want to proceed with this tool use. The tool use was rejected")
  and that Claude Code marked as a rejection: ``toolUseResult`` is ``"User rejected tool use"``, or the
  same record holds the ``[Request interrupted by user for tool use]`` text block (followed by the user's
  reason, when they gave one). A command's own output cannot pass: Bash errors start with ``Exit code``.
  Event: ``implicit-correction``, signal ``rejected-tool``, trusted like a verified correction.
- **The same failing Bash command three times** in the session (``is_error`` results, the command with its
  whitespace collapsed). Event: ``papercut`` of kind ``repeated-failure``. The command and its error text
  are the agent's own, so the lesson waits as untrusted for ``intern approve``, as for any papercut the
  agent writes (spec K7).
- **Files the agent changed** with Edit, Write, MultiEdit or NotebookEdit: the sha256 before its first
  change in the window (from ``originalFile``; a created file was absent) and the sha256 now, appended to
  ``sessions/<id>.edits.jsonl``. At most ``MAX_FILES`` files of at most ``MAX_HASH_BYTES`` each.

UserPromptSubmit (``changed_files``) compares those files with their sha now. Between Stop and the next
prompt the agent is not running, so a difference is the user's (or a tool of theirs, such as a formatter).
A file back at its pre-agent sha is ``reverted``; any other difference counts when the prompt is short or
looks like a correction. Event: ``implicit-correction``, signal ``reverted`` or ``edited-after-agent``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import events, transcript
from .fsutil import append_line, read_json, write_json

SCAN_LIMIT = 2 * 1024 * 1024  # bytes of transcript one Stop reads at most
MAX_FILES = 20
MAX_HASH_BYTES = 2 * 1024 * 1024
REPEATS = 3  # the same failing command this many times is a papercut
MAX_FAILURE_KEYS = 200
SHORT_PROMPT = 160  # characters; a changed file plus a prompt this short counts
ABSENT = "absent"
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
REJECTED = ("The user doesn't want to proceed with this tool use", "The tool use was rejected")
REJECTED_RESULT = "User rejected tool use"
INTERRUPTED = "[Request interrupted by user for tool use]"
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")


def session_file(home: Path, session_id: Any, suffix: str) -> Optional[Path]:
    if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
        return None
    return home / "sessions" / f"{session_id}.{suffix}"


def file_sha(path: str) -> Optional[str]:
    """sha256 of the file, ``ABSENT`` when there is none, None when it is too big, unreadable or not a
    regular file (a FIFO or device would block the hook)."""
    import stat

    try:
        info = os.stat(path)
    except FileNotFoundError:
        return ABSENT
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HASH_BYTES:
        return None
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ---- reading the transcript -----------------------------------------------------------------------
def window(path: Path, offset: int, limit: int = SCAN_LIMIT) -> Tuple[List[dict], int]:
    """Records after byte ``offset`` (at most ``limit`` bytes from the end), and the offset to start
    from next time. Only lines that can hold a tool call or result are parsed."""
    size = path.stat().st_size
    if offset < 0 or offset > size:
        offset = 0  # the file was replaced
    start = max(offset, size - limit)
    with path.open("rb") as handle:
        handle.seek(start)
        data = handle.read(size - start)
    if start > offset:  # cut by the limit: drop the partial first line
        cut = data.find(b"\n")
        if cut < 0:
            return [], start
        data, start = data[cut + 1:], start + cut + 1
    last = data.rfind(b"\n")
    if last < 0:
        return [], start
    records = []
    for line in data[:last].split(b"\n"):
        if b'"tool_' not in line or len(line) > transcript.MAX_LINE:
            continue
        try:
            record = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records, start + last + 1


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def _texts(content: list) -> List[str]:
    return [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]


def is_rejection(block: dict, record: dict) -> bool:
    if block.get("type") != "tool_result" or block.get("is_error") is not True:
        return False
    text = _result_text(block).lstrip()
    if not any(text.startswith(sentence) for sentence in REJECTED):
        return False
    content = transcript._content(record)
    marked = isinstance(content, list) and any(t.strip().startswith(INTERRUPTED) for t in _texts(content))
    return record.get("toolUseResult") == REJECTED_RESULT or marked


def _reason(record: dict) -> str:
    """What the user typed with the rejection, if anything."""
    content = transcript._content(record)
    if not isinstance(content, list):
        return ""
    parts = [t.replace(INTERRUPTED, "").strip() for t in _texts(content)]
    return "\n".join(part for part in parts if part)


def _norm_command(command: str) -> str:
    return " ".join(command.split())


class Scan:
    """What one Stop found in its window of the transcript."""

    def __init__(self) -> None:
        self.calls: Dict[str, Tuple[str, Any]] = {}  # tool_use id -> (name, input)
        self.order: List[Tuple[str, Any]] = []
        self.rejections: List[Dict[str, Any]] = []
        self.failures: List[Tuple[str, str]] = []  # (command, first error lines)
        self.edits: Dict[str, Dict[str, Any]] = {}  # path -> {"before", "tool"}
        self.cwd: Optional[str] = None

    def outside(self) -> bool:
        return any(transcript.is_outside(name, tool_input, self.cwd) for name, tool_input in self.order)

    def read(self, records: List[dict]) -> "Scan":
        for record in records:
            if isinstance(record.get("cwd"), str):
                self.cwd = self.cwd or record["cwd"]
            content = transcript._content(record)
            if not isinstance(content, list):
                continue
            if record.get("type") == "assistant":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        call = (str(block.get("name") or "?"), block.get("input"))
                        self.calls[str(block.get("id"))] = call
                        self.order.append(call)
            elif record.get("type") == "user":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        self._result(block, record)
        return self

    def _result(self, block: dict, record: dict) -> None:
        name, tool_input = self.calls.get(str(block.get("tool_use_id")), ("?", None))
        if is_rejection(block, record):
            self.rejections.append({"tool": name, "input": tool_input, "reason": _reason(record)})
            return
        if block.get("is_error") is True:
            if name == "Bash" and isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
                lines = _result_text(block).strip().splitlines()
                self.failures.append((_norm_command(tool_input["command"]), "\n".join(lines[:4])))
            return
        result = record.get("toolUseResult")
        if name not in EDIT_TOOLS or not isinstance(result, dict):
            return
        target = result.get("filePath") or (tool_input.get("file_path") if isinstance(tool_input, dict) else None)
        if not isinstance(target, str) or not target:
            return
        if not os.path.isabs(target) and self.cwd:
            target = os.path.join(self.cwd, target)
        if target in self.edits:
            return  # the first change in the window holds the state before the agent touched it
        original = result.get("originalFile")
        before = ABSENT if result.get("type") == "create" else (text_sha(original) if isinstance(original, str) else None)
        self.edits[target] = {"before": before, "tool": name}


# ---- Stop -------------------------------------------------------------------------------------------
def scan(home: Path, data: Dict[str, Any], events_path: Path, declared_config_dir: str = "") -> Dict[str, int]:
    """Read the new part of this session's transcript; write events and the edits ledger.
    Returns counts for tests and logs. Does nothing when the transcript is not the session's own."""
    session = data.get("session_id")
    source = transcript.session_transcript(data.get("transcript_path"), session, data.get("cwd"), declared_config_dir)
    state_path = session_file(home, session, "scan.json")
    if source is None or state_path is None:
        return {}
    state = read_json(state_path, {})
    state = state if isinstance(state, dict) and state.get("transcript") == str(source) else {"transcript": str(source)}
    try:
        records, end = window(source, int(state.get("offset") or 0))
    except (OSError, ValueError):
        return {}
    found = Scan().read(records)
    counts = {"rejections": 0, "repeated": 0, "edits": 0}
    outside: Optional[bool] = None
    project = _project(data.get("cwd"))
    for item in found.rejections:
        outside = found.outside() if outside is None else outside
        described = transcript._describe(item["tool"], item["input"])
        paths = [str(item["input"].get(k)) for k in transcript._PATH_KEYS
                 if isinstance(item["input"], dict) and item["input"].get(k)]
        events.append(events_path, "implicit-correction", signal=["rejected-tool"], session=session,
                      project=project, tool=item["tool"], paths=paths, excerpt=item["reason"],
                      rejected=described, agent_action=f"rejected tool call: {described}",
                      provenance={"source": "rejection", "verified": True, "checked": True, "outside": outside})
        counts["rejections"] += 1
    failures = state.get("failures") if isinstance(state.get("failures"), dict) else {}
    reported = set(state.get("reported") or [])
    for command, error in found.failures:
        key = hashlib.sha1(command.encode("utf-8")).hexdigest()[:16]
        failures[key] = int(failures.get(key) or 0) + 1
        if failures[key] >= REPEATS and key not in reported:
            outside = found.outside() if outside is None else outside
            reported.add(key)
            events.append(events_path, "papercut", session=session, project=project, tool="Bash",
                          target=command[:200], kind="repeated-failure", tried=command,
                          happened=f"failed {failures[key]} times: {error}",
                          agent_action=f"tools: Bash {command[:200]} (failed {failures[key]} times)",
                          provenance={"source": "transcript", "checked": True, "outside": outside, "agent": True})
            counts["repeated"] += 1
    if len(failures) > MAX_FAILURE_KEYS:
        failures = dict(list(failures.items())[-MAX_FAILURE_KEYS:])
    ledger = session_file(home, session, "edits.jsonl")
    if ledger is not None:
        _rebase(ledger, set(found.edits))
    for target, info in list(found.edits.items())[-MAX_FILES:]:
        after = file_sha(target)
        if after is None or ledger is None:
            continue
        append_line(ledger, {"path": target, "before": info["before"], "after": after, "tool": info["tool"],
                             "ts": _now()})
        counts["edits"] += 1
    state.update(offset=end, failures=failures, reported=sorted(reported)[-MAX_FAILURE_KEYS:])
    write_json(state_path, state)
    return counts


def _project(cwd: Any) -> Optional[str]:
    from . import config

    root = config.find_root(Path(cwd)) if isinstance(cwd, str) and cwd else None
    return root.name if root else None


def _latest(ledger: Path) -> Dict[str, Dict[str, Any]]:
    """The newest ledger row per path, oldest path first."""
    latest: Dict[str, Dict[str, Any]] = {}
    if not ledger.exists():
        return latest
    for row in events.read(ledger):
        if isinstance(row.get("path"), str):
            latest.pop(row["path"], None)
            latest[row["path"]] = row
    return latest


def _rebase(ledger: Path, skip: set) -> None:
    """At Stop, files from earlier turns that changed since (the agent may have used Bash) get their
    current sha as the new baseline: only changes after this Stop are the user's."""
    for target, row in list(_latest(ledger).items())[-MAX_FILES:]:
        if target in skip:
            continue
        now = file_sha(target)
        if now is not None and now != row.get("after"):
            append_line(ledger, dict(row, after=now, ts=_now(), seen=False))


# ---- UserPromptSubmit -------------------------------------------------------------------------------
def changed_files(home: Path, session_id: Any) -> List[Dict[str, Any]]:
    """Files the agent changed (per the ledger) that differ now, newest first. Each is recorded as seen,
    so the same change is reported once."""
    ledger = session_file(home, session_id, "edits.jsonl")
    if ledger is None or not ledger.exists():
        return []
    changed = []
    for target, row in list(_latest(ledger).items())[-MAX_FILES:][::-1]:
        now = file_sha(target)
        if now is None or now == row.get("after"):
            continue
        reverted = row.get("before") is not None and now == row.get("before")
        changed.append({"path": target, "reverted": reverted, "tool": row.get("tool")})
        append_line(ledger, dict(row, after=now, ts=_now(), seen=True))
    return changed


def worth_reporting(changed: List[Dict[str, Any]], prompt: str, looks_like_correction: bool) -> bool:
    if any(item["reverted"] for item in changed):
        return True
    return bool(changed) and (looks_like_correction or len(prompt.strip()) <= SHORT_PROMPT)
