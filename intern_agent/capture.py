"""Turn a signal from a capture gate into an event.

Gates (spec 6): ``user-correction`` comes from the prompt hook, ``papercut`` from the agent itself (the
skill tells it when), ``manual`` from a person, ``review-finding`` from a reviewer's report (a review
agent's finding, through the command line or ``intern import-review``), ``deferred`` for a suggestion
written to a backlog instead of being done (counted in ``intern report``, never a lesson).
``implicit-correction`` and repeated-failure papercuts are written by the hooks only (implicit.py). Nothing here calls an LLM: capture must stay cheap enough
to run on every prompt. Events only record; the distill step decides what becomes a lesson.

Provenance (spec K7): the agent can run ``intern`` itself, so stdin is never proof of where a signal came
from. A user correction is ``verified`` only when its text is the last human message of the session's
own transcript (transcript.session_transcript checks the session id, the exact path and the config
folder). That is a defence layer: the agent runs as the same OS user and could write a transcript,
which the guard's built-in rules and the permission rules from ``intern doctor`` are there to stop. A
``papercut`` or ``manual`` event from a process inside an agent session (agentenv.py) is marked
``agent``; its lesson waits as untrusted for ``intern approve``.
On the command line the transcript is found from ``CLAUDE_CODE_SESSION_ID`` and the real working
directory only; ``transcript_path``, ``session`` and ``session_id`` in stdin are ignored.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import agentenv, config, detect, events, transcript

CAPTURE_GATES = ("user-correction", "papercut", "manual", "review-finding", "deferred")
PAPERCUT_KINDS = ("broken-flag", "wrong-doc", "silent-error", "instruction-conflict", "missing-step",
                  "env-dependency", "flaky", "slow-or-costly", "repeated-failure", "other")
SEVERITIES = ("critical", "high", "medium", "low", "info")
SEVERITY_ALIASES = {"kritik": "critical", "yüksek": "high", "yuksek": "high", "orta": "medium", "düşük": "low",
                    "dusuk": "low", "bilgi": "info", "major": "high", "minor": "low", "blocker": "critical",
                    "med": "medium", "nit": "low", "note": "info", "bloklayıcı": "critical", "bloklayici": "critical",
                    "düzeltilmeli": "medium", "duzeltilmeli": "medium", "öneri": "low", "oneri": "low"}
REVIEW_FIELDS = ("reviewer", "file", "severity", "finding", "fix")
DEFERRED_FIELDS = ("item", "reason", "by")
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


def _common(data: Dict[str, Any], session: Optional[str]) -> Dict[str, Any]:
    return {"project": data.get("project") or project_name(data.get("cwd")), "session": session,
            "tool": data.get("tool") or data.get("tool_name"), "paths": _strings(data.get("paths"))}


def severity(value: Any) -> str:
    # "🔴 Kritik", "**high**", "[orta]": marks and emoji around the word are dropped
    text = re.sub(r"^[^\w]+|[^\w]+$", "", str(value or "").strip().lower())
    text = SEVERITY_ALIASES.get(text, text)
    if text not in SEVERITIES:
        raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
    return text


def correction(path: Path, prompt: str, found: detect.Detection, data: Dict[str, Any],
               from_hook: bool = True, settings: Optional[Dict[str, Dict[str, Any]]] = None,
               gate: str = "user-correction", signal: Optional[List[str]] = None,
               extra: Optional[Dict[str, Any]] = None, untrusted_reason: Optional[str] = None) -> Dict[str, Any]:
    """A ``user-correction`` event: the user's words and what the agent did just before them.

    ``from_hook`` is True only for the UserPromptSubmit hook; only that path can be ``verified``. The
    prompt hook also uses this for ``implicit-correction`` (a file the agent changed, changed back), with
    its own ``signal`` and ``extra`` fields; trust is decided the same way, from the prompt, unless
    ``untrusted_reason`` says why the event cannot be trusted at all (distill.untrusted honours it).
    """
    session = data.get("session_id") if from_hook else os.environ.get("CLAUDE_CODE_SESSION_ID")
    fields = _common(data, session)
    declared = str(((settings or config.load()).get("claude") or {}).get("config_dir") or "") if from_hook else ""
    source = transcript.session_transcript(data.get("transcript_path"), data.get("session_id"), data.get("cwd"),
                                           declared) if from_hook else None
    turn = transcript.read_turn(str(source)) if source else None
    outside = bool(data.get("outside"))
    if turn is not None:
        fields["tool"] = fields["tool"] or (turn.tools[-1] if turn.tools else None)
        fields["paths"] = fields["paths"] or turn.paths
        outside = outside or turn.outside
    provenance: Dict[str, Any] = {"outside": outside, "checked": turn is not None, "verified": False}
    if source is not None:
        last = transcript.human_messages(str(source), limit=1)
        provenance["verified"] = bool(last) and last[0][0].strip() == prompt.strip()
        if not provenance["verified"]:
            provenance["transcript"] = str(source)  # the prompt may not be written yet; distill checks again
    if extra:
        fields.update({k: v for k, v in extra.items() if v})
        provenance["source"] = "files"
    if untrusted_reason:
        provenance["untrusted"] = untrusted_reason
    return events.append(path, gate, signal=signal or found.matched,
                         score=found.score if gate == "user-correction" else None, excerpt=prompt,
                         agent_action=turn.action if turn else data.get("agent_action"),
                         provenance=provenance, **fields)


def _agent_turn(session: Optional[str]) -> Optional[transcript.AgentTurn]:
    """What the agent did in this turn and the one before, from the running session's own transcript."""
    return transcript.read_turn(transcript.find_transcript(session, os.getcwd()), turns=2)


def capture(path: Path, gate: str, data: Dict[str, Any], languages: List[str]) -> Dict[str, Any]:
    """Validate ``data`` for ``gate`` and append the event. Raises ValueError with a message for people.

    This is the command line path: whoever runs it, its stdin is not trusted (see the module docstring).
    """
    if gate not in CAPTURE_GATES:
        raise ValueError(f"--gate must be one of {', '.join(CAPTURE_GATES)}")
    data = {k: v for k, v in data.items() if k not in ("transcript_path", "session", "session_id")}
    if gate == "user-correction":
        prompt = str(data.get("prompt") or data.get("excerpt") or "")
        if not prompt.strip():
            raise ValueError("user-correction needs 'prompt'")
        found = detect.detect(prompt, languages)
        if data.get("signal"):
            found.matched = _strings(data.get("signal"))
        return correction(path, prompt, found, data, from_hook=False)

    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    fields = _common(data, session)
    turn = _agent_turn(session)
    outside = bool(data.get("outside")) or bool(turn and turn.outside)
    if gate == "review-finding":
        text = {name: str(data[name]) for name in REVIEW_FIELDS if data.get(name)}
        if not text.get("finding", "").strip():
            raise ValueError("review-finding needs 'finding'")
        text["severity"] = severity(data.get("severity") or "info")
        text.setdefault("reviewer", "review")
        line = data.get("line")
        if line not in (None, ""):
            if not str(line).strip().isdigit():
                raise ValueError("line must be a whole number")
            text["line"] = str(int(str(line).strip()))
        if text.get("file") and not fields["paths"]:
            fields["paths"] = [text["file"]]
    elif gate == "deferred":
        text = {name: str(data[name]) for name in DEFERRED_FIELDS if data.get(name)}
        if not text.get("item", "").strip():
            raise ValueError("deferred needs 'item'")
    elif gate == "papercut":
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
    provenance = {"outside": outside, "checked": turn is not None, "agent": agentenv.in_agent()}
    return events.append(path, gate, provenance=provenance, agent_action=turn.action if turn else None,
                         **fields, **text, **{k: v for k, v in scope.items() if v})
