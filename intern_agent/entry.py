"""The ``intern`` command's entry point, kept light for hooks.

Claude Code runs ``intern hook pre-tool`` before every tool call. Most calls use a tool that no lesson is
scoped to, so this module answers those from the ``tools.cache`` files (toolcache.py) and returns before
the command line, the lesson parser or the ranking code are imported. Everything else goes to cli.py.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

HOOK_EVENTS = ("user-prompt", "pre-tool", "stop")


def _tool_may_match(stdin_text: str) -> bool:
    """False only when every lesson store has a fresh cache and none lists this tool."""
    from . import config, toolcache, trust

    data = json.loads(stdin_text) if stdin_text.strip() else {}
    if not isinstance(data, dict):
        return True  # let the full path report the bad input
    tool = str(data.get("tool_name") or "")
    home = config.global_home()
    homes = [home]
    root = config.find_root(Path(str(data.get("cwd") or os.getcwd())))
    if root is not None and (root / ".intern").exists() and trust.is_trusted(home, root):
        homes.append(root / ".intern")
    for store_home in homes:
        if not (store_home / "lessons").exists():
            continue
        tools = toolcache.read(store_home)
        if tools is None or tool in tools:
            return True
    return False


def hook(event: str) -> int:
    """A hook must never break the session: any failure is one line on stderr and exit 0."""
    try:
        if os.environ.get("INTERN_DISTILLING") == "1":
            return 0
        stdin_text = sys.stdin.read()
        if event == "pre-tool" and not _tool_may_match(stdin_text):
            return 0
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
