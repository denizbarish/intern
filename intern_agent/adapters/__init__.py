"""Agent adapters: the only code that knows a particular agent's hook format (spec K1).

The core (hooks.py, guard.py, capture.py, retrieve.py) works on one **canonical hook input**, a JSON
object with Claude Code's field names because that adapter came first:

    {"session_id": str, "cwd": str, "prompt": str,            # user-prompt
     "tool_name": str, "tool_input": object,                   # pre-tool
     "transcript_path": str | null,                            # read only by the claude-code adapter path
     "agent_action": str, "outside": bool, "tool": str, "paths": [str]}   # optional, from the adapter

and answers with canonical output: ``""`` for nothing, or Claude Code's ``hookSpecificOutput`` JSON
(``additionalContext`` for added context, ``permissionDecision`` ``ask``/``deny`` with a reason). Each
adapter has two pure functions:

- ``normalize(event, data) -> dict``: the agent's hook input to canonical input. It may read the agent's
  own session file to fill ``agent_action``, ``outside``, ``tool`` and ``paths`` (what the agent did in the
  turn the user is reacting to).
- ``render(event, out) -> str``: canonical output to what the agent's hook runner expects. An adapter
  whose agent cannot "ask" turns ask into deny: a guard never fails open.

``intern hook <event> --agent claude-code|codex|generic`` picks one; claude-code is the default and its
adapter changes nothing, so existing installs behave exactly as before.
"""
from __future__ import annotations

from types import ModuleType

AGENTS = ("claude-code", "codex", "generic")
DEFAULT = "claude-code"


def get(name: str) -> ModuleType:
    if name == "claude-code":
        from . import claude_code as module
    elif name == "codex":
        from . import codex as module
    elif name == "generic":
        from . import generic as module
    else:
        raise ValueError(f"unknown agent {name!r}; use one of {', '.join(AGENTS)}")
    return module
