"""``intern doctor``: check the settings that actually protect intern, and intern's own state.

intern runs as the same OS user as the agent, so it cannot stop an agent that is set on rewriting
``~/.intern`` by itself: its guard rules and the terminal confirmation are speed bumps. The boundary is
Claude Code: permission ``deny`` rules stop the file tools, and the sandbox stops shell commands. This
command reads (never writes) the user settings and the project settings of the current folder and says
what is missing, with the JSON to add. Exit 1 when anything is missing or wrong.

Rule syntax (code.claude.com/docs/en/permissions): file paths use gitignore patterns, ``~/`` for the home
folder and ``//`` for an absolute path. ``Edit(...)`` rules cover every built-in tool that edits files
(Write, MultiEdit and NotebookEdit included); ``Write(path)`` rules are accepted but never match, so they
are not suggested. Sandbox paths go in ``sandbox.filesystem.denyWrite`` (docs/en/sandboxing).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, List, Tuple

from . import config, integrity
from .rules import RuleBook

PRIVATE_DIRS = ("", "lessons", "rules", "sessions", "archive")


def _pattern(path: Path) -> str:
    """A permission-rule path for ``path``: ``~/...`` under the home folder, else ``//abs``."""
    home = Path.home().resolve()
    real = Path(os.path.realpath(path))
    try:
        return "~/" + str(real.relative_to(home))
    except ValueError:
        return "/" + str(real)


def _sandbox_path(path: Path) -> str:
    pattern = _pattern(path)
    return pattern[1:] if pattern.startswith("//") else pattern


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def settings_files(cwd: Path) -> List[Path]:
    claude = Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))
    root = config.find_root(cwd) or cwd
    return [claude / "settings.json", root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"]


def check(cwd: Path) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """(problems, notes, the settings to add)."""
    home = config.global_home()
    claude = Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))
    problems: List[str] = []
    notes: List[str] = []
    files = settings_files(cwd)
    merged = [_read(path) for path in files]
    deny = {str(rule) for data in merged for rule in ((data.get("permissions") or {}).get("deny") or [])}
    wanted = [f"Edit({_pattern(home)}/**)", f"Edit({_pattern(claude / 'projects')}/**)",
              f"Edit({_pattern(claude)}/settings*.json)"]
    missing = [rule for rule in wanted if rule not in deny]
    for rule in missing:
        problems.append(f"permissions.deny lacks {rule}")
    sandbox = {}
    for data in merged:
        if isinstance(data.get("sandbox"), dict):
            sandbox.update(data["sandbox"])
    add: Dict[str, Any] = {}
    if missing:
        add["permissions"] = {"deny": missing}
    deny_write = set()
    for data in merged:
        fs = (data.get("sandbox") or {}).get("filesystem") or {}
        deny_write |= {str(p) for p in fs.get("denyWrite") or []}
    if sandbox.get("enabled") is True:
        needed = [_sandbox_path(home), _sandbox_path(claude / "projects")]
        lacking = [p for p in needed if p not in deny_write]
        for path in lacking:
            problems.append(f"sandbox.filesystem.denyWrite lacks {path}")
        if lacking:
            add["sandbox"] = {"filesystem": {"denyWrite": lacking}}
    else:
        notes.append("the Bash sandbox is off: shell writes to intern's files are stopped only by intern's own "
                     "guard rules (a speed bump). Turning it on with sandbox.filesystem.denyWrite for "
                     f"{_sandbox_path(home)} makes that a boundary")
    for name in PRIVATE_DIRS:
        folder = home / name if name else home
        try:
            mode = stat.S_IMODE(folder.stat().st_mode)
        except OSError:
            continue
        if mode & 0o077:
            problems.append(f"{folder} is mode {mode:o}; run: chmod 700 {folder}")
    book = RuleBook(home)
    cache = book.refresh_cache() if (home / "rules").exists() else {"active": {}, "broken": []}
    if cache["broken"]:
        problems.append(f"rule files that do not load: {', '.join(cache['broken'])}")
    if not integrity.rules_ok(home, cache["active"]):
        problems.append("active rules differ from integrity.json (changed outside intern); review "
                        "`intern rules --all`, then approve or disable each rule again in your terminal")
    if not integrity.trust_ok(home):
        problems.append("trusted_projects.json differs from integrity.json; project lessons are not recalled "
                        "until you run `intern trust` in each repository again")
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        declared = str(config.load()["claude"]["config_dir"] or "")
        from .transcript import config_dir_expected

        if not config_dir_expected(declared):
            notes.append("CLAUDE_CONFIG_DIR is not ~/.claude: set [claude] config_dir in config.toml to it, "
                         "or corrections are never verified")
    return problems, notes, add


def render(problems: List[str], notes: List[str], add: Dict[str, Any], cwd: Path) -> str:
    lines = ["intern doctor", ""]
    lines += [f"FAIL  {p}" for p in problems] or ["ok    permissions, sandbox and intern state"]
    lines += [f"note  {n}" for n in notes]
    if add:
        lines += ["", f"Add to {settings_files(cwd)[0]} (intern never writes it):", json.dumps(add, indent=2)]
    lines += ["", "intern's own guard and terminal checks are speed bumps; these settings are the boundary."]
    return "\n".join(lines) + "\n"
