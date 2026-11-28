"""Call the model that distills lessons, through a command line.

intern does not speak any provider's API. It runs a command (``claude -p`` by default), writes the prompt
to its stdin and reads one JSON object from its stdout, so any CLI that can do that works: set
``INTERN_LLM_CMD`` or ``[distill] command`` in ``config.toml``. The child runs with
``INTERN_DISTILLING=1``, which turns intern's own hooks off inside it (``claude -p`` fires them too).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from typing import Any, Dict, Optional, Tuple

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


class LLMError(RuntimeError):
    """The command could not be run, or failed: nothing was learned about the candidates."""


class ReplyError(LLMError):
    """The command answered, but not in the expected shape. Distill counts these against each candidate."""


def command(settings: Dict[str, Dict[str, Any]]) -> str:
    return os.environ.get("INTERN_LLM_CMD") or str(settings["distill"]["command"])


def run(cmd: str, prompt: str, timeout: float, cwd: Optional[str] = None) -> Dict[str, Any]:
    return parse_reply(call(cmd, prompt, timeout, cwd))


def call(cmd: str, prompt: str, timeout: float, cwd: Optional[str] = None) -> str:
    """The command's stdout for ``prompt`` on stdin; LLMError when it cannot run or fails."""
    argv = shlex.split(cmd)
    if not argv:
        raise LLMError("the distill command is empty")
    env = dict(os.environ, INTERN_DISTILLING="1")
    try:
        done = subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=timeout, env=env,
                              cwd=cwd)
    except FileNotFoundError:
        raise LLMError(f"{argv[0]} not found; set INTERN_LLM_CMD or [distill] command") from None
    except subprocess.TimeoutExpired:
        raise LLMError(f"{argv[0]} did not answer within {timeout:g}s") from None
    except OSError as exc:
        raise LLMError(f"{argv[0]}: {exc}") from None
    if done.returncode != 0:
        last = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise LLMError(f"{argv[0]} exited {done.returncode}: {last[0][:300]}")
    return done.stdout


def answer(cmd: str, prompt: str, timeout: float, cwd: Optional[str] = None) -> Tuple[str, Optional[float]]:
    """The model's reply text and its cost in USD, for free-form replies (``intern eval``).

    ``claude -p --output-format json`` wraps the reply in an envelope with ``result`` and
    ``total_cost_usd``; a command that prints bare text has no known cost (None)."""
    stdout = call(cmd, prompt, timeout, cwd)
    try:
        data = json.loads(stdout.strip())
    except ValueError:
        return stdout.strip(), None
    if isinstance(data, dict) and ("result" in data or "is_error" in data):
        if data.get("is_error"):
            raise LLMError(f"the model reported an error: {str(data.get('result') or data.get('subtype'))[:300]}")
        cost = data.get("total_cost_usd")
        cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
        return str(data.get("result") or ""), cost
    return stdout.strip(), None


def parse_object(text: str) -> Dict[str, Any]:
    """One JSON object from a reply that may wrap it in a code fence or prose; ReplyError if none."""
    return _object(text)


def _object(text: str) -> Dict[str, Any]:
    text = text.strip()
    match = _FENCE.match(text)
    if match:
        text = match.group(1)
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ReplyError("the reply holds no JSON object") from None
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            raise ReplyError("the reply's JSON does not parse") from None
    if not isinstance(data, dict):
        raise ReplyError("the reply is not a JSON object")
    return data


def parse_reply(stdout: str) -> Dict[str, Any]:
    """The answer object, from either a bare JSON reply or ``claude -p --output-format json``'s envelope."""
    data = _object(stdout)
    if "candidates" in data:
        return data
    if data.get("is_error"):
        raise LLMError(f"the model reported an error: {str(data.get('result') or data.get('subtype'))[:300]}")
    if isinstance(data.get("structured_output"), dict):
        return data["structured_output"]
    if isinstance(data.get("result"), str):
        return _object(data["result"])
    raise ReplyError("the reply has neither 'candidates' nor 'result'")
