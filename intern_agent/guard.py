"""``intern guard``: check a tool call before it runs (spec 8). Fails closed.

The PreToolUse hook calls ``run`` before recall, in this order:

1. **Built-in protection**, in code, always on, not stored in any file: a file tool (Write, Edit,
   MultiEdit, NotebookEdit; a Codex ``apply_patch`` arrives as Edit with every file in ``paths``) whose
   resolved path falls under the intern home, a project ``.intern/``, ``<claude config>/projects``,
   ``<claude config>/settings*.json``, ``$CODEX_HOME/sessions`` or ``$CODEX_HOME``'s ``hooks.json`` and
   ``config.toml`` is denied. So is a shell command
   that writes to intern's files, runs a command that grants trust (``intern approve``, ``approve-rule``,
   ``reject``, ``disable-rule``, ``trust``, ``rm``, ``config``), or runs intern with its environment altered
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
from typing import Any, Dict, List, Optional, Tuple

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
_TRUST_COMMANDS = {"approve", "approve-rule", "reject", "disable-rule", "trust", "rm", "config"}
_AGENT_VARS = re.compile(r"(?:INTERN_[A-Z_]+|CLAUDE_CONFIG_DIR|CLAUDECODE|CLAUDE_CODE_SESSION_ID|CODEX_[A-Z_]+|"
                         r"GEMINI_CLI|PATH|PYTHONPATH|PYTHONHOME)=")
_AGENT_NAMES = re.compile(r"^(?:INTERN_[A-Z_]+|CLAUDE_CONFIG_DIR|CLAUDECODE|CLAUDE_CODE_SESSION_ID|CODEX_[A-Z_]+|"
                          r"GEMINI_CLI|PATH|PYTHONPATH|PYTHONHOME)(?:=|$)")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Programs that run the rest of their arguments as a command; script, expect and unbuffer also give it a
# pseudo-terminal, which is how an agent would answer intern's /dev/tty question itself.
_WRAPPERS = {"env", "sudo", "doas", "script", "nice", "time", "nohup", "exec", "command", "xargs", "timeout",
             "stdbuf", "setsid", "unbuffer", "expect", "caffeinate", "builtin", "eval", "watch", "flock",
             "ionice", "taskset", "chrt", "su", "runuser", "sg", "nsenter", "unshare", "firejail", "bwrap",
             "chroot", "parallel", "entr", "systemd-run", "sandbox-exec", "arch"}
_PTY_WRAPPERS = {"script", "expect", "unbuffer"}
_PTY_CODE = re.compile(r"\b(?:pty|forkpty|openpty|spawn)\b")
_INTERPRETER = re.compile(r"^(?:python[0-9.]*|perl|ruby|node|sh|bash|zsh|dash|ksh|fish|osascript|php|lua|deno|bun|"
                          r"expect|tclsh)$")
_WRITERS = {"tee", "cp", "mv", "rm", "ln", "touch", "truncate", "chmod", "chown", "install", "rsync", "dd", "unlink",
            "rmdir", "mkdir", "shred"}
_ENV_CLEARS = re.compile(r"^(?:-[a-zA-Z]*[iu][a-zA-Z]*|--unset(?:=.*)?|--ignore-environment)$")
_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?[A-Za-z_]")


def shell_tool(name: str) -> bool:
    return name == "Bash" or (name.startswith("mcp__") and bool(_SHELL_MCP.search(name)))


def _config_dir() -> str:
    return os.path.realpath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))


def _codex_home() -> str:
    return os.path.realpath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


# ---- 1. built-in protection --------------------------------------------------------------------------
def protected_file(home: Path, path: str, cwd: str) -> bool:
    target = os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))
    config = _config_dir()
    if _under(target, os.path.realpath(home)):
        return True
    projects = os.path.join(config, "projects")
    if _under(target.lower(), projects.lower()) and not _memory_note(target, projects):
        return True  # transcripts and tool output; only the memory notes kept next to them stay writable
    if os.path.dirname(target) == config and os.path.basename(target).startswith("settings") \
            and target.endswith(".json"):
        return True
    if _under(target, os.path.join(config, "plugins")):
        return True  # the installed plugin: its hooks are what run intern
    codex = _codex_home()
    if _under(target, os.path.join(codex, "sessions")) or \
            target in (os.path.join(codex, "hooks.json"), os.path.join(codex, "config.toml")):
        return True
    if any(_under(target, root) for root in installed_paths()):
        return True
    return ".intern" in target.split("/")


def installed_paths() -> List[str]:
    """Where the running intern lives when it is installed (not a source checkout being worked on): the
    package folder under site-packages and the ``intern`` command on PATH."""
    import shutil

    out = []
    package = os.path.dirname(os.path.realpath(__file__))
    if "site-packages" in package.split(os.sep) or "dist-packages" in package.split(os.sep):
        out.append(package)
    found = shutil.which("intern")
    if found:
        out.append(os.path.realpath(found))
    return out


def _markers(home: Path) -> List[str]:
    config = _config_dir()
    return [str(home), os.path.realpath(home), "~/.intern", "$INTERN_HOME", "${INTERN_HOME}", ".intern/",
            "rules.cache", "tools.cache", "trusted_projects.json", "integrity.json", ".claude/projects",
            ".claude/settings", os.path.join(config, "projects"), os.path.join(config, "settings"),
            ".codex/sessions", ".codex/hooks.json", ".codex/config.toml", os.path.join(_codex_home(), "sessions"),
            "$CODEX_HOME", ".claude/plugins", os.path.join(config, "plugins"), *installed_paths()]


def _shell_parts(command: str) -> Optional[List[Tuple[List[str], List[str]]]]:
    """(argv, redirection targets) of every simple command, or None when the command does not parse."""
    import shlex

    from .transcript import _REDIRECTS, _SEPARATORS, _without_heredocs

    text = _without_heredocs(command)
    if text is None:
        return None
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return None
    parts: List[Tuple[List[str], List[str]]] = [([], [])]
    target_next = False
    for word in words:
        if target_next:
            target_next = False
            if not word.isdigit():
                parts[-1][1].append(word)
            continue
        if word in _SEPARATORS:
            parts.append(([], []))
        elif word in _REDIRECTS or re.fullmatch(r"\d+[<>]+&?", word):
            target_next = True
        elif word in ("(", ")", "{", "}"):
            return None
        else:
            parts[-1][0].append(word)
    return [part for part in parts if part[0] or part[1]]


def _intern_call(argv: List[str]) -> Optional[int]:
    """Index of the word that starts intern in this simple command, or None. Only the program itself
    counts (after assignments, and after wrappers such as env, sudo or script), so ``git -C ~/intern rm``
    or a folder named intern is not an intern call."""
    index = 0
    while index < len(argv) and _ASSIGNMENT.match(argv[index]):
        index += 1
    wrapped = False
    while index < len(argv):
        word = os.path.basename(argv[index])
        if word == "intern":
            return index
        if _INTERPRETER.match(word) and word.startswith("python"):
            rest = argv[index + 1:]
            for i, w in enumerate(rest[:-1]):
                if w == "-m" and rest[i + 1] == "intern_agent":
                    return index + 1 + i + 1
            return None
        if word in _WRAPPERS:
            wrapped = True
            index += 1
            continue
        if wrapped:  # a wrapper's options and arguments: look further for the program it runs
            index += 1
            continue
        break
    # Fail closed for programs intern does not know: any later word that is intern itself (the bare name,
    # or a path to an executable file called intern) counts as a call. A folder named intern does not.
    for later in range(index + 1, len(argv)):
        word = argv[later]
        if word == "intern" or (os.path.basename(word) == "intern" and _executable_file(word)):
            return later
    return None


def _ansi_c(text: str) -> str:
    """The text of a $'...' word as bash expands it (shlex already removed the quotes)."""
    import codecs

    try:
        return codecs.decode(re.sub(r"\\([0-7]{1,3})", lambda m: "\\x%02x" % (int(m.group(1), 8) & 0xFF), text),
                             "unicode_escape")
    except (UnicodeDecodeError, ValueError):
        return text


def _executable_file(word: str) -> bool:
    path = os.path.expanduser(word)
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _subcommand(argv: List[str], start: int) -> str:
    rest = [w for w in argv[start + 1:] if not w.startswith("-")]
    return rest[0] if rest else ""


_MEMORY_PATH = re.compile(r"[^\s'\"<>|;&]*/projects/[^/\s'\"]+/memory/[^\s'\"<>|;&]*")


_CODE_PATH = re.compile(r"(?:~|/)[^\s'\"(),;]{2,}")


def _safe_protected(home: Path, path: str, cwd: str) -> bool:
    try:
        return protected_file(home, path, cwd)
    except (OSError, ValueError):
        return False


def _memory_note(target: str, projects: str) -> bool:
    """``target`` (a real path) is a Claude Code memory note: <config>/projects/<project>/memory/..."""
    rest = os.path.relpath(target, projects).split(os.sep)
    return len(rest) >= 3 and rest[1] == "memory" and ".." not in rest


_SHELL_EXPANSION = re.compile(r"[$`*?\[\]{}()\\]")


def _protected_word(home: Path, word: str, cwd: str, markers: List[str]) -> bool:
    named = any(marker in word for marker in markers) or "projects" in word
    if named and _SHELL_EXPANSION.search(word):
        return True  # the shell will expand it into a path intern cannot see: fail closed
    if _MEMORY_PATH.fullmatch(word) and not word.endswith("/memory/"):
        try:  # a memory note: allowed only when its real path (links and .. followed) is one
            return protected_file(home, word, cwd)
        except (OSError, ValueError):
            return True
    if any(marker in word for marker in markers):
        return True
    if not word or word.startswith("-") or "=" in word[:1]:
        return False
    try:
        return protected_file(home, word, cwd)
    except (OSError, ValueError):
        return False


def _shell_reason(home: Path, command: str, cwd: str, depth: int = 0) -> Optional[Tuple[str, str]]:
    verdict = _shell_verdict(home, command, cwd, depth)
    if "$'" in command:
        # bash's $'...' escapes (\x, \u, \U, \c, octal) can spell any word; intern does not try to follow
        # them all, so such a command always goes to a person, and a deny found inside still wins.
        return strictest([verdict, ("ask", "the command uses $'...' quoting, which intern does not read; "
                                           "a person decides")])
    return verdict


def _shell_verdict(home: Path, command: str, cwd: str, depth: int) -> Optional[Tuple[str, str]]:
    trust = ("deny", f"commands that grant trust or change rules are for a person; {SEPARATE}")
    env = ("deny", f"intern must run with the agent's environment as it is; {SEPARATE}")
    state = ("deny", f"intern protects its own state and the agents' transcripts and settings; {SEPARATE}")
    markers = _markers(home)
    ansi = "$'" in command
    if ansi:  # read $'...' words the way bash will, so \x69ntern is seen as intern
        command = re.sub(r"\$'((?:[^'\\]|\\.)*)'",
                         lambda m: "'" + _ansi_c(m.group(1)).replace("'", "'\\''") + "'", command)
    mentions_intern = bool(_INTERN.search(command))
    names_state = any(marker in command for marker in markers)
    # Memory notes sit in <config>/projects next to transcripts, so a command that names that folder (or a
    # path spelled another way: a /var link, a relative path) is checked word by word on parsed words.
    mentions_state = names_state or "projects" in command
    if not (mentions_intern or mentions_state):
        return None
    parts = _shell_parts(command)
    if parts is None:
        if names_state:
            return state  # names intern's files in a form intern cannot read: assume it writes them
        if mentions_state:
            return "ask", "intern could not read this command closely enough to check it; a person decides"
        return "ask", "intern could not read this command closely enough to check it; a person decides"
    calls = [(argv, _intern_call(argv)) for argv, _ in parts]
    calls_intern = any(at is not None for _, at in calls)
    for argv, at in calls:
        if at is None:
            continue
        if _subcommand(argv, at) in _TRUST_COMMANDS:
            return trust
        before = argv[:at]
        if any(_AGENT_VARS.match(word) for word in before):
            return env
        if any(os.path.basename(word) in _PTY_WRAPPERS for word in before):
            return env
        if "env" in [os.path.basename(word) for word in before] and any(_ENV_CLEARS.match(w) for w in before):
            return env
    if calls_intern and any(argv and argv[0] in ("unset", "export") and any(_AGENT_NAMES.match(w) for w in argv[1:])
                            for argv, _ in parts):
        return env
    for argv, _ in parts:
        program = os.path.basename(argv[0]) if argv else ""
        if not _INTERPRETER.match(program):
            continue
        code = " ".join(argv[1:])
        if mentions_intern and _INTERN.search(code):
            if _PTY_CODE.search(code):
                return env  # intern started under a pseudo-terminal the agent controls
            if any(re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", code) for word in _TRUST_COMMANDS):
                return trust
        if any(marker in code for marker in markers) or \
                any(_safe_protected(home, m.group(0), cwd) for m in _CODE_PATH.finditer(code)):
            return state  # inline code that names intern's files or a protected path: assume it writes them
    if _HEREDOC_RE.search(command) and "\n" in command:
        body = command.split("\n", 1)[1]
        readers = {os.path.basename(argv[0]) for argv, _ in parts if argv}
        # cat and tee only copy the text to the target, which is checked below; any other reader (a shell,
        # an interpreter, apply_patch) may act on what the text names
        if readers - {"cat", "tee"} and (any(marker in body for marker in markers) or
                                         any(_safe_protected(home, m.group(0), cwd) for m in _CODE_PATH.finditer(body))):
            return state
    pending: List[Optional[Tuple[str, str]]] = []
    if mentions_intern:
        # A command string handed to a wrapper (eval 'x', su -c 'x', watch 'x', flock -c 'x') is a command:
        # read it again, a few levels deep, and keep its verdict. Too deep to follow: a person decides.
        for argv, _ in parts:
            for word in argv[1:]:
                if _INTERN.search(word) and re.search(r"[\s;&|<>()$`'\"\\]", word):
                    inner = word
                    if word.startswith("$"):  # $'...': bash decodes \t, \n, \xHH, \NNN, \uHHHH first
                        inner = _ansi_c(word[1:])
                    pending.append(_shell_reason(home, inner, cwd, depth + 1) if depth < 3 else
                                   ("ask", "intern is named in a command nested too deep to check; a person decides"))
        if re.search(r"\$\(|`|<\(", command):
            pending.append(("ask", "intern is named inside a command substitution intern cannot follow; "
                                   "a person decides"))
    heredoc = bool(_HEREDOC_RE.search(command)) and "\n" in command
    here = cwd
    for argv, targets in parts:
        if argv and argv[0] in ("cd", "pushd") and len(argv) > 1:
            here = os.path.join(here, os.path.expanduser(argv[-1]))  # later relative paths start here
            if _protected_word(home, argv[-1], cwd, markers) or protected_file(home, here, cwd):
                pending.append(("ask", "the command works inside a folder intern protects; a person decides"))
            continue
        cwd_now = here
        if any(_protected_word(home, target, cwd_now, markers) for target in targets):
            return state  # deny outranks anything pending
        program = os.path.basename(argv[0]) if argv else ""
        writes = program in _WRITERS or (program == "sed" and any(w.startswith("-") and "i" in w.lstrip("-")[:1]
                                                                   or w.startswith("--in-place") for w in argv[1:]))
        # a heredoc reader other than cat/tee may write a file its arguments name (python3 - <file> <<EOF)
        writes = writes or (heredoc and program not in ("cat", "tee"))
        if writes and any(_protected_word(home, word, cwd_now, markers) for word in argv[1:] if not word.startswith("-")):
            return state  # deny outranks anything pending
    return strictest(pending)


def builtin_reason(home: Path, tool: str, tool_input: Any, cwd: str) -> Optional[Tuple[str, str]]:
    """(decision, why) when the built-in protection stops this call, else None."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool in FILE_TOOLS:
        paths = [str(data[key]) for key in ("file_path", "notebook_path", "path") if data.get(key)]
        paths += [str(item) for item in (data.get("paths") or []) if isinstance(item, str) and item]
        if any(protected_file(home, path, cwd) for path in paths):
            return "deny", f"intern protects its own state and the agents' transcripts and settings; {SEPARATE}"
        if data.get("unparsed"):
            return "ask", "intern could not tell which files this patch writes; a person decides"
        return None
    if not shell_tool(tool):
        return None
    command = str(data.get("command") or data.get("cmd") or "") if data else str(tool_input or "")
    results = [_shell_reason(home, command, cwd)]
    patch = [str(item) for item in (data.get("paths") or []) if isinstance(item, str) and item]
    if any(protected_file(home, path, cwd) for path in patch):
        results.append(("deny", f"intern protects its own state and the agents' transcripts and settings; {SEPARATE}"))
    if data.get("unparsed"):
        results.append(("ask", "intern could not tell which files this patch writes; a person decides"))
    return strictest(results)


_SEVERITY = {"deny": 2, "ask": 1}


def strictest(results: List[Optional[Tuple[str, str]]]) -> Optional[Tuple[str, str]]:
    """The most severe of several verdicts: deny over ask over nothing."""
    found = [result for result in results if result]
    return max(found, key=lambda result: _SEVERITY.get(result[0], 0)) if found else None


# ---- 3. rules ----------------------------------------------------------------------------------------
def subject(tool_input: Any, keys=_TEXT_KEYS) -> str:
    """The text a rule pattern is matched against, one value per line (not capped here)."""
    if not isinstance(tool_input, dict):
        return str(tool_input or "")
    parts = [str(tool_input[key]) for key in keys if isinstance(tool_input.get(key), (str, int, float))]
    # every file a patch writes is its own line, so a rule on paths sees all of them, not only the first
    parts += [str(path) for path in (tool_input.get("paths") or []) if isinstance(path, str)]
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
    data = tool_input if isinstance(tool_input, dict) else {}
    if shell_tool(tool) and data.get("paths"):
        # a shell call that applies a patch (Codex apply_patch heredoc) writes files: Edit rules apply too
        for path in data["paths"]:
            as_edit = {"file_path": path, "new_string": data.get("command", "")}
            hits += [rule for rule in rules if rule not in hits and matches(rule, "Edit", as_edit)]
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


def run(home: Path, data: Dict[str, Any], waive_asks: bool = False) -> str:
    """Hook output for a PreToolUse input, or ``""`` when nothing stops the call.

    ``waive_asks`` (``guard.ask = "allow"``) lets a built-in ask or an ask rule through. A built-in ask
    then goes on to the rules, so a deny rule still stops the call. Asks raised because the rules could
    not be checked (state, integrity, size, a pattern that does not compile) are never waived."""
    from . import integrity

    tool = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    cwd = str(data.get("cwd") or os.getcwd())
    guarded = tool in FILE_TOOLS or shell_tool(tool)
    if not guarded and not (home / "rules").exists():
        return ""
    verdict = builtin_reason(home, tool, tool_input, cwd) if guarded else None
    if verdict and not (waive_asks and verdict[0] == "ask"):
        _record(home, data, verdict[0], "builtin")
        return _output(verdict[0], f"intern: {verdict[1]}")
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
    if rule is None or (waive_asks and rule.get("decision") == "ask"):
        return ""
    _record(home, data, str(rule.get("decision")), str(rule.get("id")), rule.get("lesson"))
    return _output(str(rule.get("decision")), reason(rule))
