"""Any agent with a hook or plugin system that can run a command and read its stdout.

Input (stdin, one JSON object; every field optional):

    {"session_id": "abc", "cwd": "/repo", "prompt": "no, use pnpm",            # user-prompt
     "tool_name": "Bash", "tool_input": {"command": "npm install"},           # pre-tool
     "agent_action": "tools: Bash npm install", "outside": false}             # what the agent just did

``session`` and ``tool`` are accepted for ``session_id`` and ``tool_name``. Name a shell tool ``Bash``
with ``tool_input.command`` and a file edit ``Edit``/``Write`` with ``tool_input.file_path`` to get the
guard's checks. No transcript is read: a correction from this path is never ``verified``, so its lesson
waits as untrusted until a person runs ``intern approve <id>``.

Output (stdout; nothing when there is nothing to say):

    {"context": "<lessons to add to the model's context>"}
    {"decision": "deny" | "ask", "reason": "..."}

The caller must treat a decision as binding and a crash or unreadable output as "stop": the guard is
fail-closed only if the caller is too.
"""
from __future__ import annotations

import json
from typing import Any, Dict

NAME = "generic"
READS_TRANSCRIPT = False


def normalize(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"transcript_path": None}
    out["session_id"] = data.get("session_id", data.get("session"))
    for key in ("cwd", "prompt", "tool_input", "agent_action", "paths"):
        if key in data:
            out[key] = data[key]
    out["tool_name"] = data.get("tool_name", data.get("tool"))
    out["outside"] = bool(data.get("outside"))
    return {key: value for key, value in out.items() if value is not None or key == "transcript_path"}


def render(event: str, out: str) -> str:
    if not out:
        return ""
    try:
        data = json.loads(out)
    except ValueError:
        return out
    specific = data.get("hookSpecificOutput") if isinstance(data, dict) else None
    if not isinstance(specific, dict):
        return out
    if specific.get("permissionDecision"):
        return json.dumps({"decision": specific["permissionDecision"],
                           "reason": specific.get("permissionDecisionReason") or ""}, ensure_ascii=False)
    if specific.get("additionalContext"):
        return json.dumps({"context": specific["additionalContext"]}, ensure_ascii=False)
    return ""
