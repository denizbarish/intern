"""The ``intern`` command's entry point, kept light for hooks.

Claude Code runs ``intern hook pre-tool`` before every tool call. This module first runs the guard
(guard.py: built-in protection, state checks, the rules in ``rules.cache``) and, when it decides, prints
the ask or deny decision and stops. A guard failure asks rather than letting the call through.
Most other calls use a tool that no lesson is scoped to, so it answers those from the ``tools.cache``
files (toolcache.py) and returns before the command line, the lesson parser or the ranking code are
imported. Everything else goes to cli.py.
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
        decision = guard.run(home, data)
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


def hook(event: str) -> int:
    """A hook must never break the session: any failure is one line on stderr and exit 0."""
    try:
        distilling = os.environ.get("INTERN_DISTILLING") == "1"
        if distilling and event != "pre-tool":
            return 0  # the guard is never turned off by this variable; recall, capture and stop are
        stdin_text = sys.stdin.read()
        out = _pre_tool(stdin_text, distilling) if event == "pre-tool" else None
        if out is None:
            from . import hooks

            out = hooks.run(event, stdin_text)
    except Exception as exc:  # noqa: BLE001 - deliberate catch-all at the hook boundary
        print(f"intern hook {event}: {type(exc).__name__}: {exc}"[:300], file=sys.stderr)
        return 0
    if out:
        print(out)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "hook" and args[1] in HOOK_EVENTS:
        return hook(args[1])
    from .cli import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    sys.exit(main())
