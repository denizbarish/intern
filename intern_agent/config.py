"""Where intern keeps its files.

Global store: ``$INTERN_HOME`` or ``~/.intern``. Project store: ``<git root>/.intern``, local only (it is
meant to be listed in ``.gitignore``). Settings (``config.toml``) arrive with the features that read them.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Optional


def global_home() -> Path:
    return Path(os.environ.get("INTERN_HOME") or Path.home() / ".intern").expanduser()


def project_root(start: Optional[Path] = None) -> Optional[Path]:
    """Top of the git work tree containing ``start``, or None outside a repository."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start or Path.cwd(),
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def project_home(start: Optional[Path] = None) -> Optional[Path]:
    root = project_root(start)
    return root / ".intern" if root else None
