from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from intern_agent.agentenv import AGENT_ENV
from intern_agent.cli import main


class FakeTTY:
    """Stands in for /dev/tty: what the prompt wrote, and the line the person types."""

    def __init__(self, answer: str) -> None:
        self.answer, self.written = answer, ""

    def write(self, text: str) -> None:
        self.written += text

    def flush(self) -> None:
        pass

    def readline(self) -> str:
        return self.answer + "\n"

    def __enter__(self) -> "FakeTTY":
        return self

    def __exit__(self, *exc) -> None:
        pass


def person_types(answer: str):
    """Patch the terminal so a person seems to type ``answer`` at the confirmation prompt."""
    from unittest import mock

    return mock.patch("intern_agent.agentenv.open_tty", lambda: FakeTTY(answer))


def no_terminal():
    from unittest import mock

    def fail():
        raise OSError("no tty")

    return mock.patch("intern_agent.agentenv.open_tty", fail)


class TempHome(unittest.TestCase):
    """Each test gets its own INTERN_HOME and working directory; nothing touches the real ~/.intern."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.work.mkdir()
        self._env = os.environ.get("INTERN_HOME")
        # The suite may itself run inside an agent session; tests start as a person in a terminal.
        self._saved_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", *AGENT_ENV)}
        self._cwd = os.getcwd()
        os.environ["INTERN_HOME"] = str(self.home)
        # Never read the real ~/.claude: transcripts are looked up under a temporary config dir.
        self.claude = self.root / "claude"
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.claude)
        for key in AGENT_ENV:
            os.environ.pop(key, None)
        os.chdir(self.work)
        # The suite runs with CLAUDE_CONFIG_DIR at a temporary folder; declare it, as a user would.
        self.home.mkdir(mode=0o700)
        (self.home / "config.toml").write_text(f'[claude]\nconfig_dir = "{self.claude}"\n', encoding="utf-8")
        self._tty = no_terminal()  # tests never reach the real terminal
        self._tty.start()

    def tearDown(self) -> None:
        self._tty.stop()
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
