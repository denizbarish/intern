"""Read what the agent just did from a Claude Code transcript.

A transcript is JSONL, one record per line, and can grow to hundreds of megabytes. Only its tail matters
here: the last assistant turn, meaning every assistant record and tool result after the latest human
message. The file is read backwards in chunks and the scan stops at that human message, so the cost is
the size of one turn, not of the session.

Record shapes (Claude Code): a human message is ``type: "user"`` with ``origin.kind == "human"``, or with
no ``origin`` and plain content; ``isMeta`` and compact summaries are not human. Assistant records are
``type: "assistant"`` whose ``message.content`` holds ``tool_use`` and ``text`` blocks. Tool results come
back as ``type: "user"`` records with ``tool_result`` blocks.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, List, Optional

CHUNK = 64 * 1024
MAX_SCAN = 16 * 1024 * 1024  # a turn larger than this is summarised from its last 16 MB
MAX_LINE = 2 * 1024 * 1024  # a longer record (a pasted dump) is skipped, not parsed
MAX_ACTION = 500

# Spec K7: lessons never come from outside content. This is an allow list: a tool counts as local only
# when it is named here; every other tool (WebFetch, WebSearch, Agent, Task, any mcp__ server, tools
# added later) counts as reading outside content.
LOCAL_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "NotebookRead", "Grep", "Glob", "LS",
               "TodoWrite", "Skill", "BashOutput", "KillShell", "KillBash", "AskUserQuestion", "ExitPlanMode",
               "EnterPlanMode"}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://\[?([^/\s:'\"\]]+)", re.I)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
# Bash commands that bring in content from outside, whatever the URL looks like.
_REMOTE_COMMANDS = re.compile(
    r"(?:^|[\s;&|(`])(?:git\s+(?:clone|pull|fetch)|npx|bunx|uvx|pipx\s+run|(?:pnpm|yarn)\s+dlx"
    r"|pip3?\s+install|gh\s+(?:issue|pr)\s+view|gh\s+api)\b")
_FETCHERS = re.compile(r"(?:^|[\s;&|(`])(?:curl|wget|http|https|xh|aria2c)\b")
_PATH_KEYS = ("file_path", "path", "notebook_path")


@dataclass
class AgentTurn:
    tools: List[str] = field(default_factory=list)
    paths: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    last_text: str = ""
    outside: bool = False

    @property
    def action(self) -> str:
        """A one-paragraph summary for the event log, at most ``MAX_ACTION`` characters."""
        parts = []
        if self.steps:
            parts.append("tools: " + "; ".join(self.steps[-8:]))
        if self.last_text:
            parts.append("said: " + self.last_text)
        return " | ".join(parts)[:MAX_ACTION]


def _lines_backwards(path: Path, limit: int = MAX_SCAN) -> Iterator[bytes]:
    """Complete lines from the end of the file, newest first; lines over ``MAX_LINE`` are dropped.

    The line being assembled is kept as a list of chunks and only each new chunk is searched for a
    newline, so one huge line costs one pass over its bytes, not one per chunk.
    """
    with path.open("rb") as handle:
        handle.seek(0, 2)
        position = handle.tell()
        scanned = 0
        parts: List[bytes] = []  # pieces of the current line, later pieces first
        size = 0
        while position > 0 and scanned < limit:
            step = min(CHUNK, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            scanned += step
            cut = chunk.rfind(b"\n")
            if cut < 0:
                size += len(chunk)
                if size <= MAX_LINE:
                    parts.append(chunk)
                else:
                    parts = []  # too long to keep; still counted, so the line is dropped whole
                continue
            if size + len(chunk) - cut - 1 <= MAX_LINE:
                line = chunk[cut + 1:] + b"".join(reversed(parts))
                if line.strip():
                    yield line
            pieces = chunk[:cut].split(b"\n")
            for line in reversed(pieces[1:]):
                if line.strip():
                    yield line
            parts, size = [pieces[0]], len(pieces[0])
        if position == 0 and size <= MAX_LINE:
            line = b"".join(reversed(parts))
            if line.strip():
                yield line


def _records_backwards(path: Path) -> Iterator[dict]:
    for raw in _lines_backwards(path):
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue  # a torn or foreign line; the rest of the transcript is still good
        if isinstance(record, dict):
            yield record


def _content(record: dict) -> Any:
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def is_human(record: dict) -> bool:
    if record.get("type") != "user" or record.get("isMeta") or record.get("isCompactSummary"):
        return False
    origin = record.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    content = _content(record)
    if isinstance(content, str):
        return True
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content) \
        and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _short(value: Any, size: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= size else text[: size - 3] + "..."


def is_outside(name: str, tool_input: Any) -> bool:
    """Did this tool call (maybe) read content from outside the user's machine and conversation?"""
    if name in LOCAL_TOOLS:
        return False
    if name != "Bash":
        return True
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else str(tool_input or "")
    if _REMOTE_COMMANDS.search(command):
        return True
    hosts = [host.lower() for host in _URL.findall(command)]
    if any(host not in _LOCAL_HOSTS for host in hosts):
        return True
    if hosts or not _FETCHERS.search(command):
        return False
    # curl or wget with a bare host ("curl example.com", "curl localhost:3000"): outside unless every
    # host-like word is local. A word that only looks like a host (out.json) errs on the outside side.
    bare = [re.split(r"[:/]", word.strip("'\""))[0].lower() for word in command.split() if not word.startswith("-")]
    bare = [host for host in bare if "." in host or host in _LOCAL_HOSTS]
    return not bare or any(host not in _LOCAL_HOSTS for host in bare)


def _describe(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return name
    for key in ("command", *_PATH_KEYS, "url", "pattern", "query", "description"):
        if tool_input.get(key):
            return f"{name} {_short(tool_input[key], 80)}"
    return name


def last_agent_turn(path: Path, turns: int = 1) -> AgentTurn:
    """The agent's last ``turns`` turns, each ending at a human message.

    When UserPromptSubmit fires, the new prompt may or may not be in the file yet; a human message with
    no agent records after it is skipped, so either way the turn the user is reacting to is returned.
    """
    turn = AgentTurn()
    blocks: List[dict] = []  # tool_use and text blocks, newest first
    seen = 0
    for record in _records_backwards(path):
        if is_human(record):
            if blocks:
                seen += 1
                if seen >= turns:
                    break
            continue
        if record.get("type") != "assistant":
            continue
        content = _content(record)
        if isinstance(content, list):
            blocks.extend(b for b in reversed(content) if isinstance(b, dict))
    for block in reversed(blocks):
        if block.get("type") == "tool_use":
            name, tool_input = str(block.get("name") or "?"), block.get("input")
            if name not in turn.tools:
                turn.tools.append(name)
            turn.steps.append(_describe(name, tool_input))
            if isinstance(tool_input, dict):
                for key in _PATH_KEYS:
                    value = tool_input.get(key)
                    if isinstance(value, str) and value and value not in turn.paths:
                        turn.paths.append(value)
            turn.outside = turn.outside or is_outside(name, tool_input)
        elif block.get("type") == "text" and str(block.get("text") or "").strip():
            turn.last_text = _short(block["text"], 200)
    return turn


def read_turn(path: Optional[str], turns: int = 1) -> Optional[AgentTurn]:
    """``last_agent_turn`` for a path from hook input; None when there is no readable transcript."""
    if not path:
        return None
    try:
        return last_agent_turn(Path(path).expanduser(), turns)
    except OSError:
        return None


_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")


def find_transcript(session_id: Optional[str], cwd: Optional[str]) -> Optional[str]:
    """``<claude config>/projects/<cwd slug>/<session>.jsonl``, else any project folder holding that session."""
    if not session_id or not _SESSION.fullmatch(session_id):
        return None
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    if cwd:
        direct = base / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{session_id}.jsonl"
        if direct.is_file():
            return str(direct)
    try:
        found = next(base.glob(f"*/{session_id}.jsonl"), None)
    except OSError:
        return None
    return str(found) if found else None
