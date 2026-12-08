"""Where intern keeps its files, and the settings in ``config.toml``.

Global store: ``$INTERN_HOME`` or ``~/.intern``. Project store: ``<git root>/.intern``, local only (it is
meant to be listed in ``.gitignore``). Settings live in ``<global store>/config.toml``; every key is
optional and falls back to ``DEFAULTS``.
"""
from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from . import toml_lite

# The distill call reads session text, so it runs bare: no tools, no MCP servers, no skills or slash
# commands, and no user, project or local settings (which is also what keeps the user's hooks and
# plugins, intern's own included, out of it).
DEFAULT_LLM_COMMAND = ("claude -p --model haiku --output-format json --no-session-persistence --tools \"\" "
                       "--strict-mcp-config --setting-sources \"\" --disable-slash-commands")

DEFAULTS: Dict[str, Dict[str, Any]] = {
    "recall": {"max_lessons": 3, "token_budget": 600, "min_title_overlap": 0.5},
    "decay": {"half_life_days": 365},
    "distill": {"command": DEFAULT_LLM_COMMAND, "timeout_seconds": 300, "batch_size": 8},
    "detect": {"languages": ["en", "tr"]},
    "promote": {"threshold": 2, "critical_threshold": 1,
                "critical_categories": ["security", "data-loss", "outbound", "deploy"]},
    "retire": {"days": 90},
    # intern eval: "" means the distill command (or INTERN_LLM_CMD) for the replayed answers, and the same
    # command again for the blind judge. Every case costs three calls.
    "eval": {"command": "", "judge_command": "", "cases": 5, "budget_usd": 1.0, "timeout_seconds": 300},
    # Set when Claude Code runs with CLAUDE_CONFIG_DIR pointing elsewhere; corrections are verified only
    # against transcripts in ~/.claude or this folder.
    "claude": {"config_dir": ""},
    # "allow" lets an ask rule through without a question. Built-in asks (a command intern cannot read,
    # a folder it protects) and asks about rules that could not be checked always stay (guard.run).
    "guard": {"ask": "ask"},
}

GUARD_ASK_VALUES = ("ask", "allow")


def global_home() -> Path:
    return Path(os.environ.get("INTERN_HOME") or Path.home() / ".intern").expanduser()


def project_root(start: Optional[Path] = None) -> Optional[Path]:
    """Top of the git work tree containing ``start``, or None outside a repository."""
    import subprocess  # here, not at the top: hooks import this module and never start git

    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start or Path.cwd(),
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def find_root(start: Path) -> Optional[Path]:
    """Like ``project_root`` but without starting git: hooks run on every prompt and tool call."""
    try:
        here = start.resolve()
    except OSError:
        return None
    for folder in (here, *here.parents):
        if (folder / ".git").exists():
            return folder
    return None


def project_home(start: Optional[Path] = None) -> Optional[Path]:
    root = project_root(start)
    return root / ".intern" if root else None


def load(home: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Settings merged over ``DEFAULTS``. A missing file is fine; a broken one or a wrong type is an error."""
    settings = copy.deepcopy(DEFAULTS)
    path = (home or global_home()) / "config.toml"
    if not path.exists():
        return settings
    try:
        data = toml_lite.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from None
    except toml_lite.TomlError as exc:
        raise ValueError(f"{path}: {exc}") from None
    for section, values in data.items():
        if section not in settings or not isinstance(values, dict):
            continue  # unknown sections belong to later versions; ignore them
        for key, value in values.items():
            if key not in settings[section]:
                continue
            expected = settings[section][key]
            if isinstance(expected, bool) or not isinstance(expected, (int, float)):
                ok = isinstance(value, type(expected))
            else:
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if isinstance(expected, list):
                ok = ok and all(isinstance(item, str) for item in value)
            if not ok:
                raise ValueError(f"{path}: {section}.{key} must be a {type(expected).__name__}")
            settings[section][key] = value
    if settings["guard"]["ask"] not in GUARD_ASK_VALUES:
        raise ValueError(f"{path}: guard.ask must be one of {', '.join(GUARD_ASK_VALUES)}")
    return settings


def set_guard_ask(value: str, home: Optional[Path] = None) -> Path:
    """Write ``guard.ask = value`` into ``config.toml``, keeping every other line as it is."""
    if value not in GUARD_ASK_VALUES:
        raise ValueError(f"guard.ask must be one of {', '.join(GUARD_ASK_VALUES)}")
    home = home or global_home()
    path = home / "config.toml"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    line = f'ask = "{value}"'
    section, start = None, None
    for i, text in enumerate(lines):
        stripped = text.strip()
        if stripped.startswith("["):
            section = stripped.strip("[]").strip()
            if section == "guard":
                start = i
            continue
        if section == "guard" and re.match(r"ask\s*=", stripped):
            lines[i] = line
            break
    else:
        if start is None:
            lines += (["", "[guard]"] if lines else ["[guard]"]) + [line]
        else:
            lines.insert(start + 1, line)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    load(home)  # the file must still read; a broken one raises here
    return path
