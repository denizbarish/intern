"""Codex CLI: hooks from ``hooks.json`` (or ``[hooks]`` in ``config.toml``) and its rollout files.

Verified against the Codex hooks documentation (developers.openai.com/codex/hooks) and the generated
schemas in github.com/openai/codex (``codex-rs/hooks/schema/generated``), 2026-11-28:

- Every hook gets one JSON object on stdin with ``session_id``, ``transcript_path``, ``cwd``,
  ``hook_event_name``; ``UserPromptSubmit`` adds ``prompt``, ``PreToolUse`` adds ``tool_name`` and
  ``tool_input``. Shell calls (including unified exec) arrive as ``Bash``, file edits as ``apply_patch``,
  both with ``tool_input.command``; MCP tools as ``mcp__server__tool``.
- Output uses the same ``hookSpecificOutput`` shape as Claude Code: ``additionalContext`` for
  UserPromptSubmit and PreToolUse, ``permissionDecision: "deny"`` for PreToolUse. The schema lists
  ``ask`` too, but the documentation describes only deny (and allow with ``updatedInput``), so this
  adapter turns every ask into a deny that says why: an unsupported answer must not let the call run.
- ``Stop`` expects JSON on stdout when it exits 0; this adapter prints ``{}`` when it has nothing to say.
- Hosted tools such as web search run no PreToolUse hook, and the docs call tool hooks "a useful
  guardrail, not a complete enforcement boundary". The guard covers what reaches the hook, no more.

Rollout files (``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<session id>.jsonl``) are, per the docs,
"not a stable interface for hooks". This reader was written from the record shapes of Codex CLI 0.166
(observed, not documented): ``{"type": "response_item", "payload": {...}}`` where the payload is a
``message`` (``role`` user, assistant or developer; ``content`` items ``input_text`` / ``output_text``),
a ``function_call`` (``name``, ``arguments`` as a JSON string), a ``custom_tool_call`` (``name``,
``input`` as text), a ``local_shell_call`` (``action.command`` as a list) or a ``web_search_call``.
Codex also writes its own context into user messages (``<environment_context>``, the AGENTS.md text);
those are not the person. Anything it does not recognise counts as outside content (fail closed).

Trust: nothing in a Codex hook process ties the hook to its rollout file the way
``CLAUDE_CODE_SESSION_ID`` does for Claude Code, so a correction captured here is never ``verified``;
its lesson waits as untrusted until a person runs ``intern approve <id>``. The rollout is read only for
context (what the agent did, whether it read outside content), and only from under the sessions folder.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import transcript

NAME = "codex"
READS_TRANSCRIPT = False
SHELL_TOOLS = {"shell", "exec_command", "local_shell", "container.exec", "shell_command", "Bash"}
INJECTED = ("<environment_context>", "<user_instructions>", "# AGENTS.md", "<subagent_notification>",
            "<turn_aborted>", "<user_shell_command>")
ASK_AS_DENY = ("intern would ask a person before this call, and Codex hooks cannot ask, so it is denied. "
               "If you mean it, run it yourself in your own terminal. Reason: ")
# Header lines the way apply_patch reads them: surrounding blanks and spacing do not matter.
_PATCH_PATH = re.compile(r"^\s*\*\*\*\s*(?:(?:Add|Update|Delete)\s+File|Move\s+to)\s*:\s*(.+?)\s*$", re.M | re.I)
_PATCH_HEADER = re.compile(r"^\s*\*\*\*", re.M)
_SESSION = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def patch_paths(text: str) -> List[str]:
    """The files an ``apply_patch`` patch adds, updates, deletes or moves to, in order, without repeats."""
    out: List[str] = []
    for path in _PATCH_PATH.findall(text or ""):
        if path not in out:
            out.append(path)
    return out


def _command(value: Any) -> str:
    if isinstance(value, list):
        return shlex.join(str(part) for part in value)
    return str(value or "")


def canonical_tool(name: str, tool_input: Any) -> Tuple[str, Any]:
    """A Codex tool call as the core sees it: shell calls are ``Bash`` with a string ``command``, patches
    are ``Edit`` with every file in ``paths`` (the first also as ``file_path``) and the patch as
    ``new_string``, so the guard checks every file and rules see the new text."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if name == "apply_patch":
        patch = str(data.get("command") or data.get("input") or data.get("patch") or
                    (tool_input if isinstance(tool_input, str) else ""))
        paths = patch_paths(patch)
        data_out = {"file_path": paths[0] if paths else "", "paths": paths, "new_string": patch}
        if not paths and _PATCH_HEADER.search(patch):
            data_out["unparsed"] = True  # a patch whose files intern cannot name: the guard asks
        return "Edit", data_out
    if name in SHELL_TOOLS:
        command = data.get("command") if "command" in data else data.get("cmd")
        if command is None and isinstance(tool_input, (str, list)):
            command = tool_input
        text = _command(command)
        if "apply_patch" in text and _PATCH_HEADER.search(text):
            # apply_patch fed a heredoc through the shell writes files like the apply_patch tool does. The
            # call stays a shell call (every shell check still runs); the guard also checks these paths.
            paths = patch_paths(text)
            return "Bash", {"command": text, "paths": paths, **({} if paths else {"unparsed": True}),
                            **({"workdir": data["workdir"]} if data.get("workdir") else {})}
        return "Bash", {"command": _command(command), **({"workdir": data["workdir"]} if data.get("workdir") else {})}
    return name, tool_input


# ---- the rollout file -------------------------------------------------------------------------------
def safe_rollout(path: Any, session_id: Any) -> Optional[Path]:
    """``path`` resolved, when it is a ``rollout-*.jsonl`` file under ``$CODEX_HOME/sessions`` whose name
    ends with this session's id; else None."""
    if not isinstance(path, str) or not path or not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
        return None
    try:
        resolved = Path(os.path.realpath(Path(path).expanduser()))
        resolved.relative_to(Path(os.path.realpath(codex_home() / "sessions")))
    except (OSError, ValueError):
        return None
    if not (resolved.name.startswith("rollout-") and resolved.name.endswith(f"{session_id}.jsonl")):
        return None
    return resolved if resolved.is_file() else None


def _texts(payload: Dict[str, Any], kinds: Tuple[str, ...]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(str(item.get("text") or "") for item in content
                     if isinstance(item, dict) and item.get("type") in kinds)


def is_human(payload: Dict[str, Any]) -> bool:
    if payload.get("type") != "message" or payload.get("role") != "user":
        return False
    text = _texts(payload, ("input_text", "text")).lstrip()
    return bool(text) and not text.startswith(INJECTED)


def _call(payload: Dict[str, Any]) -> Optional[Tuple[str, Any]]:
    kind = payload.get("type")
    if kind == "function_call":
        try:
            arguments = json.loads(str(payload.get("arguments") or "{}"))
        except ValueError:
            arguments = {"raw": str(payload.get("arguments"))[:200]}
        return canonical_tool(str(payload.get("name") or "?"), arguments)
    if kind == "custom_tool_call":
        name = str(payload.get("name") or "?")
        text = str(payload.get("input") or "")
        return canonical_tool(name, {"input": text} if name != "apply_patch" else {"command": text})
    if kind == "local_shell_call":
        action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
        return "Bash", {"command": _command(action.get("command"))}
    if kind == "web_search_call":
        return "WebSearch", {}
    if kind in ("tool_search_call", "image_generation_call", "computer_call", "mcp_call"):
        return kind, {}
    return None


def last_turn(path: Path) -> transcript.AgentTurn:
    """The agent's last turn in a rollout file: tools, files, last words, and whether it read outside
    content. A human message with nothing after it (the prompt being submitted) is skipped."""
    turn = transcript.AgentTurn()
    items: List[Tuple[str, Any]] = []  # ("call", (name, input)) or ("text", str), newest first
    cwd: Optional[str] = None
    for record in transcript._records_backwards(path):
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if record.get("type") in ("turn_context", "session_meta") and isinstance(payload.get("cwd"), str):
            cwd = cwd or payload["cwd"]
        if record.get("type") != "response_item":
            continue
        if is_human(payload):
            if items:
                break
            continue
        call = _call(payload)
        if call is not None:
            items.append(("call", call))
        elif payload.get("type") == "message" and payload.get("role") == "assistant":
            text = _texts(payload, ("output_text", "text"))
            if text.strip():
                items.append(("text", text))
    for kind, value in reversed(items):
        if kind == "text":
            turn.last_text = transcript._short(value, 200)
            continue
        name, tool_input = value
        if name not in turn.tools:
            turn.tools.append(name)
        turn.steps.append(transcript._describe(name, tool_input))
        if isinstance(tool_input, dict):
            for path_value in [tool_input.get("file_path"), *(tool_input.get("paths") or [])]:
                if isinstance(path_value, str) and path_value and path_value not in turn.paths:
                    turn.paths.append(path_value)
        turn.outside = turn.outside or transcript.is_outside(name, tool_input, cwd)
    return turn


def read_turn(path: Any, session_id: Any) -> Optional[transcript.AgentTurn]:
    safe = safe_rollout(path, session_id)
    if safe is None:
        return None
    try:
        return last_turn(safe)
    except OSError:
        return None


# ---- the adapter --------------------------------------------------------------------------------------
def normalize(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
    out = {key: data[key] for key in ("session_id", "cwd", "prompt") if key in data}
    out["transcript_path"] = None  # the Claude Code transcript checks never apply here
    if event == "pre-tool":
        out["tool_name"], out["tool_input"] = canonical_tool(str(data.get("tool_name") or ""), data.get("tool_input"))
    elif event == "user-prompt":
        turn = read_turn(data.get("transcript_path"), data.get("session_id"))
        if turn is not None:
            out.update(agent_action=turn.action, outside=turn.outside, paths=turn.paths[:10],
                       tool=turn.tools[-1] if turn.tools else None)
    return out


def render(event: str, out: str) -> str:
    if event == "stop":
        return out or "{}"
    if not out:
        return ""
    try:
        data = json.loads(out)
    except ValueError:
        return out
    specific = data.get("hookSpecificOutput") if isinstance(data, dict) else None
    if isinstance(specific, dict) and specific.get("permissionDecision") == "ask":
        specific["permissionDecision"] = "deny"
        specific["permissionDecisionReason"] = ASK_AS_DENY + str(specific.get("permissionDecisionReason") or "")
        return json.dumps(data, ensure_ascii=False)
    return out
