"""Is this process running inside a coding agent's session, and is a person at the keyboard?

The agent runs ``intern`` through its shell tool as the same OS user, so intern alone cannot be a security
boundary against it. The boundary is Claude Code's own permission rules and sandbox (``intern doctor``
prints them). What this module adds is a speed bump: lessons written from an agent process are stored as
``untrusted``, and the commands that grant trust refuse to run from one and ask a person on
``/dev/tty`` to type the id back. Clearing these variables (``env -u``, ``env -i``) or faking a terminal
(``script``) gets past the check; the built-in guard rules deny those commands and the permission rules
are what stop the agent for real. An agent can also start ``intern approve`` under a pseudo-terminal it
controls (``pty.fork``, ``expect``) with a clean environment and type the id itself: an accepted risk,
written down in docs/security.md. The guard denies such commands when they call intern.

A variable counts when it is present at all, even empty:

- ``CLAUDE_CODE_SESSION_ID``: documented, set in Claude Code's Bash tool and hook subprocesses.
- ``CLAUDECODE``: set to ``1`` by Claude Code in its subprocesses (observed, not in the env var docs).
- ``CODEX_SANDBOX``, ``CODEX_SANDBOX_NETWORK_DISABLED``: set by Codex CLI in sandboxed commands.
- ``GEMINI_CLI``: set to ``1`` by Gemini CLI in its shell tool.
"""
from __future__ import annotations

import os
from typing import IO, Callable, Mapping, Optional, Tuple

AGENT_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED",
             "GEMINI_CLI")
REFUSAL = "run this yourself in a separate terminal: an agent session cannot grant trust"


def in_agent(env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return any(name in env for name in AGENT_ENV)


def open_tty() -> IO[str]:
    """The controlling terminal, never stdin: a pipe into stdin is not a person.

    ``open("/dev/tty", "r+")`` fails on macOS (a tty is not seekable, so the buffered read-write object
    raises io.UnsupportedOperation); an unbuffered FileIO under a write-through text wrapper works on
    macOS and Linux."""
    import io

    return io.TextIOWrapper(io.FileIO("/dev/tty", "r+"), encoding="utf-8", write_through=True)


def person_confirms(question: str, token: str, opener: Optional[Callable[[], IO[str]]] = None) -> Tuple[bool, str]:
    """(True, "") when a person typed ``token`` on the terminal, else (False, why not)."""
    if in_agent():
        return False, REFUSAL
    try:
        tty = (opener or open_tty)()
    except OSError:
        return False, "no terminal to ask; " + REFUSAL
    with tty:
        tty.write(f"{question}\nType {token} to confirm: ")
        tty.flush()
        answer = tty.readline().strip()
    if answer != token:
        return False, "not confirmed"
    return True, ""
