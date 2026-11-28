"""What ``intern hook <event>`` does with a canonical hook input (adapters/ turns each agent's input into
it, and the output back). The transcript-based parts (verified corrections, implicit signals) apply only
when the input comes from Claude Code with its own session transcript.

- ``user-prompt`` (UserPromptSubmit): records a correction candidate when the prompt looks like one, and
  an implicit correction when a file the agent changed was changed back (implicit.py), then adds the
  lessons that match the prompt as ``additionalContext``.
- ``pre-tool`` (PreToolUse): entry.py runs the guard first (guard.py); when it asks or denies, the hook
  ends there. Otherwise this adds the lessons scoped to the tool about to run (``Bash:git push`` right
  before the push).
- ``stop`` (Stop): reads the new part of the transcript for rejected tool calls, repeated failing
  commands and the files the agent changed (implicit.py), then starts ``intern distill`` in the
  background when new candidates are waiting.

Each lesson put into context is written once to the global ``stats.jsonl`` as an ``exposure``
(counters.py), and at most once per session (``sessions/<session_id>.jsonl``). When ``integrity.json``
no longer matches the live state (integrity.py), recall leaves out project stores whose trust changed
and shows only lessons a person approved or that came from a verified correction.

Hooks never fail the session: the caller turns any error into one stderr line and exit 0. Inside a
distill run (``INTERN_DISTILLING=1``) recall, capture and stop are no-ops, because the ``claude -p`` that
distill starts fires them; the guard still runs.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import capture, config, counters, detect, events, guard, integrity, retrieve, toolcache
from .entry import HOOK_EVENTS as EVENTS
from .fsutil import append_line
from .store import Store, all_lessons, stores_for
SESSION_TTL = timedelta(days=7)
RETRY_AFTER = timedelta(hours=1)  # after a failed distill, Stop waits this long before trying again
LOG_LIMIT = 1024 * 1024
_SESSION_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _settings() -> Dict[str, Dict[str, Any]]:
    try:
        return config.load()
    except ValueError as exc:
        print(f"intern: {exc}; using defaults", file=sys.stderr)
        return copy.deepcopy(config.DEFAULTS)


def _session_path(home: Path, session_id: Any) -> Optional[Path]:
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id) or session_id.startswith("."):
        return None
    return home / "sessions" / f"{session_id}.jsonl"


def shown_in_session(path: Optional[Path]) -> List[str]:
    """Lesson ids already injected in this session. The file is append-only JSONL, so two hooks of one
    session running at once (a prompt and a tool call) both keep what they wrote."""
    if path is None:
        return []
    return [str(i) for row in events.read(path) for i in (row.get("shown") or []) if isinstance(row, dict)]


def _recall(data: Dict[str, Any], query: retrieve.Query, settings: Dict[str, Dict[str, Any]],
            tool_only: bool) -> str:
    home = config.global_home()
    stores = stores_for(Path(query.cwd))
    trust_ok = integrity.trust_ok(home)
    rules_ok = integrity.rules_ok(home, guard.state(home).get("active") or {})
    if not trust_ok:
        stores = [store for store in stores if store.name == "global"]
    if tool_only:
        for store in stores:  # the fast path in entry.py found a stale cache; make it fresh again
            if store.lessons_dir.exists() and toolcache.read(store.home) is None:
                store.refresh_tools_cache()
    held = integrity.withheld(home)  # saved untrusted, never approved: whatever the file says now
    lessons = [(name, lesson) for name, lesson in all_lessons(stores) if lesson.id not in held]
    if not (trust_ok and rules_ok):
        approved = integrity.approved(home)
        lessons = [(name, lesson) for name, lesson in lessons
                   if lesson.id in approved or lesson.source == ["user-correction"]]
    if tool_only and not any(lesson.scope.tools for _, lesson in lessons):
        return ""
    path = _session_path(home, data.get("session_id"))
    shown = shown_in_session(path)
    result = retrieve.recall(lessons, query, settings, tool_only=tool_only, skip=shown)
    if result.suspect:
        print(f"intern: skipped lessons with stale citations: {', '.join(result.suspect)}", file=sys.stderr)
    if result.hits and path is not None:
        append_line(path, {"shown": [hit.lesson.id for hit in result.hits],
                           "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    if result.hits:
        counters.record_exposures(Store(home, "global").stats_path, [hit.lesson.id for hit in result.hits],
                                  data.get("session_id"), "pre-tool" if tool_only else "user-prompt")
    return result.text


def _output(event_name: str, text: str) -> str:
    if not text:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}},
                      ensure_ascii=False)


def user_prompt(data: Dict[str, Any], settings: Dict[str, Dict[str, Any]]) -> str:
    prompt = str(data.get("prompt") or "")
    cwd = str(data.get("cwd") or os.getcwd())
    found = detect.detect(prompt, settings["detect"]["languages"])
    events_path = Store(config.global_home(), "global").events_path
    if found.candidate:
        capture.correction(events_path, prompt, found, data, settings=settings)
    _implicit(data, prompt, found, events_path, settings)
    query = retrieve.Query(prompt=prompt, cwd=cwd, project=capture.project_name(cwd))
    return _output("UserPromptSubmit", _recall(data, query, settings, tool_only=False))


def _implicit(data: Dict[str, Any], prompt: str, found: detect.Detection, events_path: Path,
              settings: Dict[str, Dict[str, Any]]) -> None:
    """A file the agent changed is different now: the user undid or redid its work (implicit.py)."""
    from . import implicit

    home = config.global_home()
    declared = str((settings.get("claude") or {}).get("config_dir") or "")
    seen = implicit.refresh(home, data, declared)  # a turn stopped with Esc had no Stop to record its edits
    changed = implicit.changed_files(home, data.get("session_id"))
    if not implicit.worth_reporting(changed, prompt, found.candidate):
        return
    signal = ["reverted"] if any(item["reverted"] for item in changed) else ["edited-after-agent"]
    extra = {"paths": [item["path"] for item in changed][:10],
             "reverted": [item["path"] for item in changed if item["reverted"]][:10]}
    # A changed file alone proves nothing: a background process of the agent can change it after the turn.
    why = None
    if not found.candidate:
        why = "the prompt is not a correction; a changed file alone does not show who changed it"
    elif seen["background"]:
        why = "a background command of the agent may still be running and could have changed the file"
    elif not seen["read"]:
        why = "the session transcript could not be read to rule out the agent's own edits"
    capture.correction(events_path, prompt, found, data, settings=settings, gate="implicit-correction",
                       signal=signal, extra=extra, untrusted_reason=why)


def pre_tool(data: Dict[str, Any], settings: Dict[str, Dict[str, Any]]) -> str:
    cwd = str(data.get("cwd") or os.getcwd())
    query = retrieve.Query(cwd=cwd, tool=str(data.get("tool_name") or ""), tool_input=data.get("tool_input"),
                           project=capture.project_name(cwd))
    return _output("PreToolUse", _recall(data, query, settings, tool_only=True))


def spawn_distill(home: Path) -> None:
    """Start ``intern distill`` detached from the hook: the hook returns at once, the run goes on alone."""
    import subprocess  # only Stop needs it

    log = home / "distill.log"
    home.mkdir(parents=True, exist_ok=True)
    restart = log.exists() and log.stat().st_size > LOG_LIMIT
    # The log quotes model errors and event text: owner-only, like every other intern file.
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if restart else os.O_APPEND), 0o600)
    try:
        os.chmod(log, 0o600)
        subprocess.Popen([sys.executable, "-m", "intern_agent", "distill"], cwd=str(home),
                         env=dict(os.environ, INTERN_DISTILLING="1"), stdin=subprocess.DEVNULL,
                         stdout=fd, stderr=fd, start_new_session=True, close_fds=True)
    finally:
        os.close(fd)


def _clean_sessions(home: Path) -> None:
    folder = home / "sessions"
    if not folder.is_dir():
        return
    cutoff = time.time() - SESSION_TTL.total_seconds()
    for path in [*folder.glob("*.jsonl"), *folder.glob("*.json")]:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def stop(data: Dict[str, Any], settings: Dict[str, Dict[str, Any]],
         launch: Optional[Callable[[Path], None]] = None) -> str:
    from . import distill  # only Stop needs it, and it pulls in the LLM runner

    from . import implicit

    home = config.global_home()
    _clean_sessions(home)
    store = Store(home, "global")
    try:
        implicit.scan(home, data, store.events_path, str((settings.get("claude") or {}).get("config_dir") or ""))
    except Exception as exc:  # noqa: BLE001 - a broken scan must not keep distill from starting
        print(f"intern: implicit scan failed: {type(exc).__name__}: {exc}"[:300], file=sys.stderr)
    if distill.failed_recently(store, RETRY_AFTER) or not distill.pending(store):
        return ""
    (launch or spawn_distill)(home)
    return ""


def run(event: str, stdin_text: str, launch: Optional[Callable[[Path], None]] = None) -> str:
    """Hook output for ``event`` (``""`` for none). Raises on bad input; the CLI makes that harmless."""
    if os.environ.get("INTERN_DISTILLING") == "1":
        return ""
    if event not in EVENTS:
        raise ValueError(f"unknown hook event {event!r}; use one of {', '.join(EVENTS)}")
    data = json.loads(stdin_text) if stdin_text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("hook input must be a JSON object")
    settings = _settings()
    if event == "user-prompt":
        return user_prompt(data, settings)
    if event == "pre-tool":
        return pre_tool(data, settings)
    return stop(data, settings, launch)
