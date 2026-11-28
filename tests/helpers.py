from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from intern_agent.cli import main


class TempHome(unittest.TestCase):
    """Each test gets its own INTERN_HOME and working directory; nothing touches the real ~/.intern."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.work.mkdir()
        self._env = os.environ.get("INTERN_HOME")
        self._saved_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SESSION_ID")}
        self._cwd = os.getcwd()
        os.environ["INTERN_HOME"] = str(self.home)
        # Never read the real ~/.claude: transcripts are looked up under a temporary config dir.
        self.claude = self.root / "claude"
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.claude)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.chdir(self.work)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._env is None:
            os.environ.pop("INTERN_HOME", None)
        else:
            os.environ["INTERN_HOME"] = self._env
        self._tmp.cleanup()

    def git_init(self) -> None:
        subprocess.run(["git", "init", "-q"], cwd=self.work, check=True)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(list(argv))
            except SystemExit as exc:  # argparse errors
                code = exc.code if isinstance(exc.code, int) else 2
        return code, out.getvalue(), err.getvalue()
