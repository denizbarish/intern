"""The ``intern`` command's entry point, kept light for hooks.

Claude Code runs ``intern hook pre-tool`` before every tool call. This module first runs the guard
(guard.py: built-in protection, state checks, the rules in ``rules.cache``) and, when it decides, prints
the ask or deny decision and stops. A guard failure asks rather than letting the call through.
Most other calls use a tool that no lesson is scoped to, so it answers those from the ``tools.cache``
files (toolcache.py) and returns before the command line, the lesson parser or the ranking code are
imported. Everything else goes to cli.py.

``intern hook <event> --agent codex|generic`` first turns the agent's hook input into the canonical one
and, at the end, the canonical output into the agent's (adapters/). Without ``--agent`` (or with
``claude-code``) nothing is converted.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

HOOK_EVENTS = ("user-prompt", "pre-tool", "stop")


def _pre_tool(stdin_text: str, distilling: bool = False) -> Optional[str]:
    """The guard's decision, ``""`` when the call needs nothing more, None to go on to the full path.
    Inside a distill run only the guard runs; recall stays off."""
    from . import config, guard, toolcache, trust

    data = json.loads(stdin_text) if stdin_text.strip() else {}
    if not isinstance(data, dict):
        return None  # let the full path report the bad input
    home = config.global_home()
    try:
        decision = guard.run(home, data, waive_asks=_asks_waived(home))
    except Exception as exc:  # noqa: BLE001 - fail closed: a broken guard asks, never lets the call through
        decision = json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "ask",
            "permissionDecisionReason": f"intern guard failed ({type(exc).__name__}: {exc}"[:200] + "); "
                                        "run `intern doctor`"}})
    if decision or distilling:
        return decision
    tool = str(data.get("tool_name") or "")
    homes = [home]
    root = config.find_root(Path(str(data.get("cwd") or os.getcwd())))
    if root is not None and (root / ".intern").exists() and trust.is_trusted(home, root):
        homes.append(root / ".intern")
    for store_home in homes:
        if not (store_home / "lessons").exists():
            continue
        tools = toolcache.read(store_home)
        if tools is None or tool in tools:
            return None
    return ""


def _asks_waived(home: Path) -> bool:
    """``guard.ask = "allow"`` in config.toml. An unreadable config keeps every ask."""
    from . import config

    try:
        return config.load(home)["guard"]["ask"] == "allow"
    except Exception:  # noqa: BLE001 - fail closed
        return False


def _fail_closed(event: str, agent: str, exc: Exception) -> str:
    """For a pre-tool hook of another agent, a failure in the adapter must not let the call through."""
    if event != "pre-tool":
        return ""
    reason = f"intern hook failed ({type(exc).__name__}: {exc}"[:200] + "); run `intern doctor`"
    out = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                             "permissionDecisionReason": reason}})
    try:
        from .adapters import get

        return get(agent).render(event, out)
    except Exception:  # noqa: BLE001 - the adapter itself is broken: deny in the shape both formats read
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                  "permissionDecisionReason": reason}})


def hook(event: str, agent: str = "claude-code") -> int:
    """A hook must never break the session: any failure is one line on stderr and exit 0."""
    adapter, guarded = None, False
    try:
        distilling = os.environ.get("INTERN_DISTILLING") == "1"
        if distilling and event != "pre-tool":
            if agent == "codex" and event == "stop":
                print("{}")  # Codex reads JSON from a Stop hook that exits 0
            return 0  # the guard is never turned off by this variable; recall, capture and stop are
        stdin_text = sys.stdin.read()
        if agent != "claude-code":
            from .adapters import get

            adapter = get(agent)
            data = json.loads(stdin_text) if stdin_text.strip() else {}
            if not isinstance(data, dict):
                raise ValueError("hook input must be a JSON object")
            stdin_text = json.dumps(adapter.normalize(event, data))
        out = _pre_tool(stdin_text, distilling) if event == "pre-tool" else None
        # The guard has run (it fails closed by itself). A later failure is recall's and lets the call
        # through, unless the guard had stopped it and only the conversion failed.
        guarded = not out
        if out is None:
            from . import hooks

            out = hooks.run(event, stdin_text)
        if adapter is not None:
            out = adapter.render(event, out)
    except Exception as exc:  # noqa: BLE001 - deliberate catch-all at the hook boundary
        print(f"intern hook {event}: {type(exc).__name__}: {exc}"[:300], file=sys.stderr)
        out = _fail_closed(event, agent, exc) if agent != "claude-code" and not guarded else ""
        if agent == "codex" and event == "stop":
            out = "{}"
    if out:
        print(out)
    return 0


def _hook_args(args: list) -> Optional[tuple]:
    """(event, agent) for ``hook <event> [--agent NAME]``, None for anything else (argparse handles it)."""
    from .adapters import AGENTS  # a tuple in a module with no other imports: cheap

    if len(args) == 2 and args[0] == "hook" and args[1] in HOOK_EVENTS:
        return args[1], "claude-code"
    if len(args) == 4 and args[0] == "hook" and args[1] in HOOK_EVENTS and args[2] == "--agent" \
            and args[3] in AGENTS:
        return args[1], args[3]
    if len(args) == 3 and args[0] == "hook" and args[1] in HOOK_EVENTS and args[2].startswith("--agent=") \
            and args[2].split("=", 1)[1] in AGENTS:
        return args[1], args[2].split("=", 1)[1]
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    parsed = _hook_args(args)
    if parsed is not None:
        return hook(*parsed)
    from .cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
