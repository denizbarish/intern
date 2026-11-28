"""Turn a signal from a capture gate into an event.

Gates (spec 6): ``user-correction`` comes from the prompt hook, ``papercut`` from the agent itself (the
skill tells it when), ``manual`` from a person. Nothing here calls an LLM: capture must stay cheap enough
to run on every prompt. Events only record; the distill step decides what becomes a lesson.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config, detect, events, transcript

CAPTURE_GATES = ("user-correction", "papercut", "manual")
PAPERCUT_KINDS = ("broken-flag", "wrong-doc", "silent-error", "instruction-conflict", "missing-step",
                  "env-dependency", "flaky", "slow-or-costly", "other")
PAPERCUT_FIELDS = ("target", "kind", "tried", "expected", "happened", "fix", "workaround")
MANUAL_FIELDS = ("note", "title", "context", "did", "instead", "why", "do", "dont")
SCOPE_FIELDS = ("tools", "intents")


def project_name(cwd: Optional[str]) -> Optional[str]:
    root = config.find_root(Path(cwd or "."))
    return root.name if root else None


def _strings(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",")]
    return [str(item) for item in value or [] if str(item).strip()] if isinstance(value, list) else []


def _common(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"project": data.get("project") or project_name(data.get("cwd")),
            "session": data.get("session") or data.get("session_id"),
            "tool": data.get("tool") or data.get("tool_name"),
            "paths": _strings(data.get("paths"))}


def correction(path: Path, prompt: str, found: detect.Detection, data: Dict[str, Any]) -> Dict[str, Any]:
    """A ``user-correction`` event: the user's words and what the agent did just before them."""
    fields = _common(data)
    turn = transcript.read_turn(data.get("transcript_path"))
    outside = bool(data.get("outside"))
    if turn is not None:
        fields["tool"] = fields["tool"] or (turn.tools[-1] if turn.tools else None)
        fields["paths"] = fields["paths"] or turn.paths
        outside = outside or turn.outside
    return events.append(path, "user-correction", signal=found.matched, score=found.score, excerpt=prompt,
                         agent_action=turn.action if turn else data.get("agent_action"),
                         provenance={"outside": outside, "checked": turn is not None}, **fields)


def _agent_turn(data: Dict[str, Any], fields: Dict[str, Any]) -> Optional[transcript.AgentTurn]:
    """What the agent did in this turn and the one before, from the session's own transcript.

    The agent calls ``intern capture`` itself, so its word that it read nothing outside cannot be
    trusted alone: intern looks at the transcript of the running session (``CLAUDE_CODE_SESSION_ID``,
    which Claude Code sets for its Bash tool, or ``--session``).
    """
    session = fields.get("session") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    fields["session"] = session
    path = data.get("transcript_path") or transcript.find_transcript(session, data.get("cwd") or os.getcwd())
    return transcript.read_turn(path, turns=2)


def capture(path: Path, gate: str, data: Dict[str, Any], languages: List[str]) -> Dict[str, Any]:
    """Validate ``data`` for ``gate`` and append the event. Raises ValueError with a message for people."""
    if gate not in CAPTURE_GATES:
        raise ValueError(f"--gate must be one of {', '.join(CAPTURE_GATES)}")
    if gate == "user-correction":
        prompt = str(data.get("prompt") or data.get("excerpt") or "")
        if not prompt.strip():
            raise ValueError("user-correction needs 'prompt'")
        found = detect.detect(prompt, languages)
        if data.get("signal"):
            found.matched = _strings(data.get("signal"))
        return correction(path, prompt, found, data)

    fields = _common(data)
    turn = _agent_turn(data, fields)
    outside = bool(data.get("outside")) or bool(turn and turn.outside)
    if gate == "papercut":
        missing = [name for name in ("target", "kind", "happened") if not str(data.get(name) or "").strip()]
        if missing:
            raise ValueError(f"papercut needs {', '.join(missing)}")
        if data["kind"] not in PAPERCUT_KINDS:
            raise ValueError(f"kind must be one of {', '.join(PAPERCUT_KINDS)}")
        text = {name: str(data[name]) for name in PAPERCUT_FIELDS if data.get(name)}
    else:
        text = {name: str(data[name]) for name in MANUAL_FIELDS if data.get(name)}
        if not (text.get("note") or text.get("title")):
            raise ValueError("manual needs 'note' or 'title'")
    scope = {name: _strings(data.get(name)) for name in SCOPE_FIELDS}
    return events.append(path, gate, provenance={"outside": outside, "checked": turn is not None},
                         agent_action=turn.action if turn else None,
                         **fields, **text, **{k: v for k, v in scope.items() if v})
