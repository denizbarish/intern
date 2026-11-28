"""``intern guard``: check a tool call before it runs (spec 8). Fails closed.

The PreToolUse hook calls ``run`` before recall, in this order:

1. **Built-in protection**, in code, always on, not stored in any file: a file tool (Write, Edit,
   MultiEdit, NotebookEdit) whose resolved path falls under the intern home, a project ``.intern/``,
   ``<claude config>/projects`` or ``<claude config>/settings*.json`` is denied. So is a shell command
   that writes to intern's files, runs a command that grants trust (``intern approve``, ``approve-rule``,
   ``reject``, ``disable-rule``, ``trust``, ``rm``), or runs intern with its environment altered
   (``env -u``, ``env -i``, ``script``, ``unset``, ``INTERN_HOME=`` and the like). These are speed
   bumps: the agent runs as the same OS user, and the real boundary is Claude Code's permission rules and
   sandbox (``intern doctor``).
2. **State checks**: when a rule file does not load, the rules cache cannot be read, the active rules
   differ from ``integrity.json``, or the tool input is longer than ``MAX_SUBJECT`` while rules apply,
   every guarded call (shell or file edit) is asked about.
3. **Rules**: the active ``hook-check`` rules from ``rules.cache``. A Bash command is split into simple
   commands (at ``;``, ``&&``, ``||``, ``|``, ``&`` and newlines) with ``#`` comments removed; a rule fires
   when its ``pattern`` matches one of them and its ``unless`` does not match that same one. Edit and
   Write input is matched as the file path and new text, one value per line (``re.M``). A rule for tool
   ``*`` sees only the command or the file path.

Shell-like MCP tools (``mcp__...`` with bash, shell, exec, run or terminal in the name) count as Bash.
``INTERN_DISTILLING`` does not turn the guard off. The cache is trusted only while it is newer than the
rules folder and every rule file; when stale it is rebuilt once from the files. Each enforced cache
entry must also hash to the sha ``integrity.json`` recorded for it; when one differs, is missing or was
added, the cache is rebuilt from the rule files, and if those do not match the record either, every
guarded call is asked about.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .fsutil import append_line

CACHE = "rules.cache"
MAX_SUBJECT = 50_000  # characters of tool input matched; rule patterns are vetted against this size
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_SHELL_MCP = re.compile(r"bash|shell|exec|run|terminal", re.I)
_TEXT_KEYS = ("command", "file_path", "path", "notebook_path", "content", "new_string", "new_source", "url",
              "query", "pattern", "prompt")
_TARGET_KEYS = ("command", "file_path", "notebook_path", "path")
ASK_TAMPER = "intern state changed outside intern; run `intern doctor`"
SEPARATE = "run this yourself in a separate terminal"
_INTERN = re.compile(r"(?<![\w.-])(?:intern|intern_agent)(?![\w.-])")
_TRUST_COMMANDS = {"approve", "approve-rule", "reject", "disable-rule", "trust", "rm"}
_ALTERED_ENV = re.compile(r"(?<![\w-])env\s+(?:\S+\s+)*?(?:-[a-zA-Z]*[iu]|--unset|--ignore-environment)|"
                          r"(?<![\w-])(?:script|unset|exec\s+env)(?![\w-])|"
                          r"(?<![\w])(?:INTERN_[A-Z_]+|CLAUDE_CONFIG_DIR|CLAUDECODE|CLAUDE_CODE_SESSION_ID|"
                          r"CODEX_[A-Z_]+|GEMINI_CLI)=")
_WRITES = re.compile(r">|(?<![\w-])(?:tee|cp|mv|rm|ln|touch|truncate|chmod|chown|install|rsync|dd|unlink|rmdir|"
                     r"mkdir|perl|ruby|node|echo|printf|python[0-9.]*)(?![\w-])|(?<![\w-])sed\s+(?:\S+\s+)*?-[a-zA-Z]*i")
_HARMLESS_REDIRECT = re.compile(r"\d*>&\d|\d*>\s*/dev/null")


def shell_tool(name: str) -> bool:
    return name == "Bash" or (name.startswith("mcp__") and bool(_SHELL_MCP.search(name)))


def _config_dir() -> str:
    return os.path.realpath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


# ---- 1. built-in protection --------------------------------------------------------------------------
def protected_file(home: Path, path: str, cwd: str) -> bool:
    target = os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))
    config = _config_dir()
    if _under(target, os.path.realpath(home)) or _under(target, os.path.join(config, "projects")):
        return True
    if os.path.dirname(target) == config and os.path.basename(target).startswith("settings") \
            and target.endswith(".json"):
        return True
    return ".intern" in target.split("/")


def _markers(home: Path) -> List[str]:
    config = _config_dir()
    return [str(home), os.path.realpath(home), "~/.intern", "$INTERN_HOME", "${INTERN_HOME}", ".intern/",
            "rules.cache", "tools.cache", "trusted_projects.json", "integrity.json", ".claude/projects",
            ".claude/settings", os.path.join(config, "projects"), os.path.join(config, "settings")]


def _intern_subcommands(command: str) -> Optional[List[str]]:
    """The sub-command of every intern call in ``command``; None when it does not parse."""
    from .transcript import _segments

    found = []
    for argv in _segments(command) or [None]:  # type: ignore[list-item]
        if argv is None:
            return None
        for index, word in enumerate(argv):
            base = os.path.basename(word)
            if base == "intern" or (word == "intern_agent" and index and argv[index - 1] == "-m"):
                rest = [w for w in argv[index + 1:] if not w.startswith("-")]
                found.append(rest[0] if rest else "")
                break
    return found


def builtin_reason(home: Path, tool: str, tool_input: Any, cwd: str) -> Optional[str]:
    """Why the built-in protection denies this call, or None."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool in FILE_TOOLS:
        paths = [str(data[key]) for key in ("file_path", "notebook_path", "path") if data.get(key)]
        if any(protected_file(home, path, cwd) for path in paths):
            return f"intern protects its own state and Claude Code's transcripts and settings; {SEPARATE}"
        return None
    if not shell_tool(tool):
        return None
    command = str(data.get("command") or data.get("cmd") or "") if data else str(tool_input or "")
    if _INTERN.search(command):
        subcommands = _intern_subcommands(command)
        if subcommands is None or _TRUST_COMMANDS & set(subcommands):
            return f"commands that grant trust or change rules are for a person; {SEPARATE}"
        if _ALTERED_ENV.search(command):
            return f"intern must run with the agent's environment as it is; {SEPARATE}"
    if any(marker in command for marker in _markers(home)):
        if _WRITES.search(_HARMLESS_REDIRECT.sub(" ", command)):
            return f"intern protects its own state and Claude Code's transcripts and settings; {SEPARATE}"
    return None


# ---- 3. rules ----------------------------------------------------------------------------------------
def subject(tool_input: Any, keys=_TEXT_KEYS) -> str:
    """The text a rule pattern is matched against, one value per line (not capped here)."""
    if not isinstance(tool_input, dict):
        return str(tool_input or "")
    parts = [str(tool_input[key]) for key in keys if isinstance(tool_input.get(key), (str, int, float))]
    if keys is _TEXT_KEYS:
        for edit in tool_input.get("edits") or []:
            if isinstance(edit, dict) and isinstance(edit.get("new_string"), str):
                parts.append(edit["new_string"])
    return "\n".join(parts)


def simple_commands(command: str) -> List[str]:
    """``command`` split at shell separators outside quotes, ``#`` comments removed."""
    out, current, quote, i = [], [], "", 0
    while i < len(command):
        char = command[i]
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"' and i + 1 < len(command):
                current.append(command[i + 1])
                i += 1
        elif char in "'\"":
            quote = char
            current.append(char)
        elif char == "\\" and i + 1 < len(command):
            current.append(command[i:i + 2])
            i += 1
        elif char == "#" and (not current or current[-1].isspace()):
            while i < len(command) and command[i] != "\n":
                i += 1
            continue
        elif char in ";|&\n":
            out.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    out.append("".join(current))
    return [part.strip() for part in out if part.strip()]


def _search(pattern: Any, text: str) -> bool:
    return bool(pattern) and re.search(str(pattern), text, re.M) is not None


def matches(rule: Dict[str, Any], tool: str, tool_input: Any) -> bool:
    wanted = rule.get("tool")
    effective = "Bash" if shell_tool(tool) else tool
    if wanted not in ("*", effective):
        return False
    if wanted == "*":
        texts = [subject(tool_input, _TARGET_KEYS)]
    else:
        texts = [subject(tool_input)]
    if effective == "Bash":
        texts = [part for text in texts for part in simple_commands(text)]
    return any(_search(rule.get("pattern"), text) and not (rule.get("unless") and _search(rule["unless"], text))
               for text in texts)


def decide(rules: List[Dict[str, Any]], tool: str, tool_input: Any) -> Optional[Dict[str, Any]]:
    """The rule that fires: a deny before an ask, else the first match in id order."""
    hits = [rule for rule in rules if matches(rule, tool, tool_input)]
    hits.sort(key=lambda rule: (rule.get("decision") != "deny", str(rule.get("id"))))
    return hits[0] if hits else None


def reason(rule: Dict[str, Any]) -> str:
    return f"intern rule {rule.get('id')}: {rule.get('message')} (lesson {rule.get('lesson')})"


# ---- state -------------------------------------------------------------------------------------------
def read_cache(home: Path) -> Optional[Dict[str, Any]]:
    """The cache, an empty one when there is no rules folder, None when missing, broken or stale."""
    folder = home / "rules"
    try:
        if not folder.exists():
            return {"rules": [], "broken": [], "active": {}}
        stamp = (home / CACHE).stat().st_mtime
        if folder.stat().st_mtime > stamp:
            return None
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.endswith(".md") and entry.stat().st_mtime > stamp:
                    return None
        data = json.loads((home / CACHE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list) or \
            not isinstance(data.get("active"), dict):
        return None
    return data


def state(home: Path) -> Dict[str, Any]:
    """The cache, rebuilt from the rule files when stale; ``{"error": ...}`` when that fails too."""
    data = read_cache(home)
    if data is None:
        try:
            from .rules import RuleBook  # stale cache only: parse the rule files and write the cache again

            data = RuleBook(home).refresh_cache()
        except Exception as exc:  # noqa: BLE001 - any failure here must ask, not let the call through
            return {"rules": [], "broken": [], "active": {}, "error": f"{type(exc).__name__}: {exc}"}
    return data


def active(home: Path) -> List[Dict[str, Any]]:
    return [rule for rule in state(home)["rules"] if isinstance(rule, dict)]


def _rebuilt(home: Path) -> Optional[Dict[str, Any]]:
    """The cache rebuilt from the rule files, when those match ``integrity.json`` (file shas and, if
    recorded, entry shas); else None."""
    from . import integrity
    from .rules import RuleBook

    try:
        data = RuleBook(home).refresh_cache()
    except Exception:  # noqa: BLE001 - a failure here must ask
        return None
    if data.get("broken") or not integrity.rules_ok(home, data.get("active") or {}):
        return None
    if integrity.entries_ok(home, data.get("rules")) is False:
        return None
    return data


def _output(decision: str, why: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                              "permissionDecisionReason": why}}, ensure_ascii=False)


def _record(home: Path, data: Dict[str, Any], decision: str, rule: str, lesson: Any = None) -> None:
    from datetime import datetime, timezone

    session = data.get("session_id") if isinstance(data.get("session_id"), str) else None
    try:
        append_line(home / "stats.jsonl", {"type": "blocked", "rule": rule, "lesson": lesson, "decision": decision,
                                           "tool": str(data.get("tool_name") or ""), "session": session,
                                           "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds")})
    except OSError:
        pass  # a full disk must not let the call through either; the decision still stands


def run(home: Path, data: Dict[str, Any]) -> str:
    """Hook output for a PreToolUse input, or ``""`` when nothing stops the call."""
    from . import integrity

    tool = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    cwd = str(data.get("cwd") or os.getcwd())
    guarded = tool in FILE_TOOLS or shell_tool(tool)
    if not guarded and not (home / "rules").exists():
        return ""
    why = builtin_reason(home, tool, tool_input, cwd) if guarded else None
    if why:
        _record(home, data, "deny", "builtin")
        return _output("deny", f"intern: {why}")
    current = state(home)
    if guarded:
        if current.get("error") or current.get("broken"):
            detail = current.get("error") or "broken rule files: " + ", ".join(current["broken"])
            _record(home, data, "ask", "state")
            return _output("ask", f"intern: rules could not be read ({detail}); {ASK_TAMPER}")
        if not integrity.rules_ok(home, current.get("active") or {}):
            _record(home, data, "ask", "integrity")
            return _output("ask", f"intern: {ASK_TAMPER}")
        recorded = integrity.entries_ok(home, current.get("rules"))
        if recorded is False or (recorded is None and current.get("rules")):
            current = _rebuilt(home)  # the cache's entries differ from the record: trust only the rule files
            if current is None:
                _record(home, data, "ask", "integrity")
                return _output("ask", f"intern: {ASK_TAMPER}")
    rules = [rule for rule in current["rules"] if isinstance(rule, dict)]
    effective = "Bash" if shell_tool(tool) else tool
    relevant = [rule for rule in rules if rule.get("tool") in ("*", effective)]
    if not relevant:
        return ""
    if len(subject(tool_input)) > MAX_SUBJECT:
        _record(home, data, "ask", "size")
        return _output("ask", f"intern: tool input over {MAX_SUBJECT} characters is too long to check")
    try:
        rule = decide(relevant, tool, tool_input)
    except re.error as exc:
        _record(home, data, "ask", "state")
        return _output("ask", f"intern: a rule pattern does not compile ({exc}); {ASK_TAMPER}")
    if rule is None:
        return ""
    _record(home, data, str(rule.get("decision")), str(rule.get("id")), rule.get("lesson"))
    return _output(str(rule.get("decision")), reason(rule))
