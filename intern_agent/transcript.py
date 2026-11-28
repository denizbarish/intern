"""Read what the agent just did from a Claude Code transcript.

A transcript is JSONL, one record per line, and can grow to hundreds of megabytes. Only its tail matters
here: the last assistant turn, meaning every assistant record and tool result after the latest human
message. The file is read backwards in chunks and the scan stops at that human message, so the cost is
the size of one turn, not of the session.

Record shapes (Claude Code): a human message is ``type: "user"`` with ``origin.kind == "human"``, or with
no ``origin`` and plain content; ``isMeta`` and compact summaries are not human. Assistant records are
``type: "assistant"`` whose ``message.content`` holds ``tool_use`` and ``text`` blocks. Tool results come
back as ``type: "user"`` records with ``tool_result`` blocks.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, List, Optional

CHUNK = 64 * 1024
MAX_SCAN = 16 * 1024 * 1024  # a turn larger than this is summarised from its last 16 MB
MAX_LINE = 2 * 1024 * 1024  # a longer record (a pasted dump) is skipped, not parsed
MAX_ACTION = 500

# Spec K7: lessons never come from outside content. This is an allow list: a tool counts as local only
# when it is named here; every other tool (WebFetch, WebSearch, Agent, Task, any mcp__ server, tools
# added later) counts as reading outside content.
LOCAL_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "NotebookRead", "Grep", "Glob", "LS",
               "TodoWrite", "Skill", "BashOutput", "KillShell", "KillBash", "AskUserQuestion", "ExitPlanMode",
               "EnterPlanMode"}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://\[?([^/\s:'\"\]]+)", re.I)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
# Bash is fail-closed too: a command is local only when every segment (split at |, &&, ||, ;, & and
# newlines) runs a program named here, found on PATH in a system folder under its own name (a copy or
# link of curl named "cat" does not pass), with no option that loads a script or runs other programs
# (sed/awk -f and -e, rg --pre, sort --compress-program, find -exec and -fprint, git hooks and filters)
# and no prefix assignment outside a short safe list (PATH=, GIT_*=, PAGER= and the like are outside).
# Anything that runs project code (make, npm run, pytest, python, node) counts as outside: that code can fetch anything.
LOCAL_COMMANDS = {"ls", "cat", "head", "tail", "grep", "rg", "find", "sed", "awk", "wc", "sort", "uniq", "cut",
                  "tr", "mkdir", "cp", "mv", "rm", "touch", "chmod", "diff", "jq", "tee", "stat", "basename",
                  "dirname", "realpath", "date", "which", "du"}
BUILTINS = {"cd", "echo", "printf", "pwd", "true", "false", "test", "[", "set", "export"}  # the shell's own
SYSTEM_BIN = ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin")
WRAPPERS = {"sudo", "time", "nice"}
# git: only read-only subcommands that run no hooks, filters or configured programs. commit, merge,
# rebase, checkout, switch, pull, am and push run hooks; add and restore run clean/smudge filters.
# Even these read the repository's config, which can name programs (diff.external, a textconv driver,
# core.pager, core.fsmonitor, core.hooksPath, filters, gpg): they count as local only while no config
# git reads (the repository's, the worktree's, the user's) sets any of those or includes another file,
# and diff, log and show also need --no-ext-diff. A config that cannot be read counts as outside.
GIT_LOCAL = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame"}
GIT_NO_EXT_DIFF = {"diff", "log", "show"}
_GIT_ENV = ("GIT_DIR", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
            "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS")
_GIT_CONFIG_CACHE: dict = {}  # path -> (mtime_ns, size, clean)
GIT_LISTS = {"branch": {"--list", "-l", "-a", "-r", "-v", "-vv", "--all", "--remotes", "--show-current"},
             "tag": {"--list", "-l"}}  # local only when every argument is one of these
_GIT_RUNS = re.compile(r"^--(?:ext-diff|textconv)\b")
_FIND_RUNS = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
# Command prefix assignments: only these leave a program's behaviour alone (PATH, LD_*, DYLD_*, GIT_*,
# PAGER, EDITOR, PYTHONPATH, NODE_OPTIONS and every other name can make it run something else).
_SAFE_ASSIGN = re.compile(r"(?:LANG|LC_[A-Z]+|TZ|NO_COLOR|CI|PYTHONDONTWRITEBYTECODE|FORCE_COLOR)=")
# Options that load a script or start a program, per command.
_SED_SHORT = set("nErsuz")
_SED_LONG = {"--quiet", "--silent", "--regexp-extended", "--separate", "--unbuffered", "--null-data", "--posix",
             "--debug", "--sandbox"}
_AWK_OPTIONS = {"-F", "-v", "--field-separator", "--assign"}  # every other awk option is outside
_RG_RUNS = re.compile(r"^(?:--pre(?:-glob)?|--search-zip|-[a-zA-Z]*z[a-zA-Z]*)(?:=|$)")
_SORT_RUNS = re.compile(r"^--compress-program")
_AWK_RUNS = re.compile(r"\bsystem\b|\bgetline\b|\|")
_SED_RUNS = re.compile(r"(^|[;{}\n])\s*[0-9,$/]*[ewrRW]\b|/[gpIiMm0-9]*[ewW](\s|;|$)")
READ_TOOLS = {"Read", "NotebookRead", "Grep", "Glob", "LS"}
_FOREIGN_DIRS = {"node_modules", "vendor", ".venv", "venv", "site-packages", "dist-packages"}
_SEPARATORS = {"|", "||", "&&", ";", "&", "|&", ";;"}
_REDIRECTS = {">", ">>", "<", ">&", "<&", "&>", ">|", "<>", "&>>"}
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_PATH_KEYS = ("file_path", "path", "notebook_path")


@dataclass
class AgentTurn:
    tools: List[str] = field(default_factory=list)
    paths: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    last_text: str = ""
    outside: bool = False

    @property
    def action(self) -> str:
        """A one-paragraph summary for the event log, at most ``MAX_ACTION`` characters."""
        parts = []
        if self.steps:
            parts.append("tools: " + "; ".join(self.steps[-8:]))
        if self.last_text:
            parts.append("said: " + self.last_text)
        return " | ".join(parts)[:MAX_ACTION]


def _lines_backwards(path: Path, limit: int = MAX_SCAN) -> Iterator[bytes]:
    """Complete lines from the end of the file, newest first; lines over ``MAX_LINE`` are dropped.

    The line being assembled is kept as a list of chunks and only each new chunk is searched for a
    newline, so one huge line costs one pass over its bytes, not one per chunk.
    """
    with path.open("rb") as handle:
        handle.seek(0, 2)
        position = handle.tell()
        scanned = 0
        parts: List[bytes] = []  # pieces of the current line, later pieces first
        size = 0
        while position > 0 and scanned < limit:
            step = min(CHUNK, position)
            position -= step
            handle.seek(position)
            chunk = handle.read(step)
            scanned += step
            cut = chunk.rfind(b"\n")
            if cut < 0:
                size += len(chunk)
                if size <= MAX_LINE:
                    parts.append(chunk)
                else:
                    parts = []  # too long to keep; still counted, so the line is dropped whole
                continue
            if size + len(chunk) - cut - 1 <= MAX_LINE:
                line = chunk[cut + 1:] + b"".join(reversed(parts))
                if line.strip():
                    yield line
            pieces = chunk[:cut].split(b"\n")
            for line in reversed(pieces[1:]):
                if line.strip():
                    yield line
            parts, size = [pieces[0]], len(pieces[0])
        if position == 0 and size <= MAX_LINE:
            line = b"".join(reversed(parts))
            if line.strip():
                yield line


def _records_backwards(path: Path) -> Iterator[dict]:
    for raw in _lines_backwards(path):
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue  # a torn or foreign line; the rest of the transcript is still good
        if isinstance(record, dict):
            yield record


def _content(record: dict) -> Any:
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def is_human(record: dict) -> bool:
    if record.get("type") != "user" or record.get("isMeta") or record.get("isCompactSummary"):
        return False
    origin = record.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    content = _content(record)
    if isinstance(content, str):
        return True
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content) \
        and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _short(value: Any, size: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= size else text[: size - 3] + "..."


def _without_heredocs(command: str) -> Optional[str]:
    """The command with here-document bodies removed (they are data), newlines turned into ``;``.
    None when a here-document never ends."""
    lines, out, waiting = command.split("\n"), [], []
    for line in lines:
        if waiting:
            if line.strip() == waiting[0]:
                waiting.pop(0)
            continue
        out.append(line)
        waiting.extend(match.group(2) for match in _HEREDOC.finditer(line))
    if waiting:
        return None
    return " ; ".join(_HEREDOC.sub(" ", line) for line in out)


def _segments(command: str) -> Optional[List[List[str]]]:
    """argv of every simple command in ``command``, or None when it does not parse."""
    import shlex  # only Bash tool calls need it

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
    segments: List[List[str]] = [[]]
    skip_next = False
    for word in words:
        if skip_next:
            skip_next = False
            continue
        if word in _SEPARATORS:
            segments.append([])
        elif word in _REDIRECTS or re.fullmatch(r"\d+[<>]+&?", word):
            skip_next = True  # the file name after a redirection is not a command word
        elif word in ("(", ")", "{", "}"):
            return None  # subshells and groups: not worth reading closely; fail closed
        else:
            segments[-1].append(word)
    return [segment for segment in segments if segment]


# Programs whose real file has another name: Debian alternatives and multi-call binaries.
PROGRAM_ALIASES = {"awk": {"mawk", "gawk", "nawk", "original-awk"}, "sh": {"dash", "bash"},
                   "vi": {"vim", "nvim"}, "python3": {"python3.%d" % minor for minor in range(8, 20)}}
MULTI_CALL = {"coreutils", "busybox", "toybox"}


def _system_program(word: str) -> bool:
    """``word`` runs the real program of that name from a system folder."""
    import shutil  # only Bash tool calls need it

    if "/" in word:
        return False  # a path chosen by the command: could be anything
    found = shutil.which(word)
    if not found or os.path.dirname(found) not in SYSTEM_BIN:
        return False
    real = os.path.realpath(found)
    name = os.path.basename(real)
    # GNU builds under a prefixed name (Ubuntu 26.04 diverts rm to gnurm; gsed, gawk) are the same program.
    if name not in (word, "gnu" + word, "g" + word) and name not in PROGRAM_ALIASES.get(word, ()) \
            and name not in MULTI_CALL:
        return False  # a renamed program: /usr/local/bin/cat that is really curl
    return _root_owned(real)


def _root_owned(path: str) -> bool:
    """The file and every folder above it belong to root and only root can write them. Folders a user
    owns (Homebrew, /usr/local on many Macs, ~/.local) fail: an agent running as the user could put any
    program there under a harmless name."""
    import stat

    current = path
    while True:
        try:
            info = os.stat(current)
        except OSError:
            return False
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not (
                stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX and current == "/tmp"):
            return False
        parent = os.path.dirname(current)
        if parent == current:
            return True
        current = parent


def _sed_options_local(args: List[str]) -> bool:
    for arg in args:
        if arg == "--" or not arg.startswith("-") or arg == "-":
            continue
        if arg.startswith("--"):
            if arg.split("=", 1)[0] not in _SED_LONG and not arg.startswith("--in-place"):
                return False  # --file, --expression and anything unknown
        elif not arg.startswith("-i") and not set(arg[1:]) <= _SED_SHORT:
            return False  # -f, -e and clusters holding them
    return True


def _awk_options_local(args: List[str]) -> bool:
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if not arg.startswith("-") or arg == "-":
            continue
        if arg == "--":
            break
        name = arg.split("=", 1)[0]
        if name in _AWK_OPTIONS:
            skip = "=" not in arg
        elif arg[:2] in ("-F", "-v"):
            continue  # -F, and -vname=value
        else:
            return False  # -f, -e, -E, -i, -l, --source, --include, --load, ...
    return True


def _config_clean(text: str) -> bool:
    """No key in this git config names a program, and it includes no other file."""
    section, sub = "", False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            close = line.find("]")
            if close < 0:
                return False
            header = line[1:close].strip()
            name = header.split(None, 1)[0].split(".", 1)
            section, sub = name[0].lower(), " " in header or len(name) > 1
            line = line[close + 1:].strip()
            if not line or line[0] in "#;":
                continue
        key = line.split("=", 1)[0].strip().lower()
        if section in ("include", "includeif", "pager", "filter", "gpg"):
            return False
        if section == "core" and key in ("pager", "fsmonitor", "hookspath"):
            return False
        if section == "diff" and (key == "external" or (sub and key in ("textconv", "command"))):
            return False
        if section == "log" and key == "showsignature":
            return False
    return True


def _clean_file(path: Path) -> bool:
    try:
        info = path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    cached = _GIT_CONFIG_CACHE.get(str(path))
    if cached and cached[:2] == (info.st_mtime_ns, info.st_size):
        return cached[2]
    try:
        clean = info.st_size <= 1024 * 1024 and _config_clean(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        clean = False
    _GIT_CONFIG_CACHE[str(path)] = (info.st_mtime_ns, info.st_size, clean)
    return clean


def git_configs(cwd: Optional[str]) -> Optional[List[Path]]:
    """The config files git reads for a command run in ``cwd`` (system config aside), None when the
    repository layout cannot be followed."""
    home = Path.home()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    files = [home / ".gitconfig", (Path(xdg) if xdg else home / ".config") / "git" / "config"]
    folder = Path(os.path.realpath(cwd or os.getcwd()))
    for parent in (folder, *folder.parents):
        marker = parent / ".git"
        if marker.is_dir():
            return files + [marker / "config", marker / "config.worktree"]
        if marker.is_file():
            try:
                line = marker.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            if not line.startswith("gitdir:"):
                return None
            gitdir = Path(line[len("gitdir:"):].strip())
            gitdir = gitdir if gitdir.is_absolute() else parent / gitdir
            common = gitdir
            try:
                pointer = (gitdir / "commondir").read_text(encoding="utf-8").strip()
                common = Path(pointer) if Path(pointer).is_absolute() else gitdir / pointer
            except FileNotFoundError:
                pass
            except OSError:
                return None
            return files + [common / "config", gitdir / "config.worktree"]
    return files


def _git_config_clean(cwd: Optional[str]) -> bool:
    if any(name in os.environ for name in _GIT_ENV):
        return False
    configs = git_configs(cwd)
    return configs is not None and all(_clean_file(path) for path in configs)


def _git_local(args: List[str], cwd: Optional[str] = None) -> bool:
    if not args or args[0].startswith("-"):
        return not args  # global options (-c, -C, --config-env, --exec-path, ...) can run anything
    sub, rest = args[0], args[1:]
    if sub in GIT_LISTS:
        return all(arg in GIT_LISTS[sub] for arg in rest) and _git_config_clean(cwd)
    if sub not in GIT_LOCAL:
        return False
    if any(_GIT_RUNS.match(arg) for arg in rest):
        return False
    if sub in GIT_NO_EXT_DIFF and "--no-ext-diff" not in rest:
        return False
    return _git_config_clean(cwd)


def _local_argv(argv: List[str], cwd: Optional[str] = None) -> bool:
    words = list(argv)
    while words and _ASSIGNMENT.match(words[0]):
        if not _SAFE_ASSIGN.match(words[0]):
            return False
        words.pop(0)
    while words and words[0] in WRAPPERS:
        words.pop(0)
        while words and (words[0].startswith("-") or words[0].isdigit()):
            words.pop(0)
    if not words:
        return True  # only (safe) assignments
    name, args = words[0], words[1:]
    if name in ("export", "set"):
        # export PATH=/tmp/x (or any name off the safe list) changes what every later command runs
        return all(not _ASSIGNMENT.match(arg) or bool(_SAFE_ASSIGN.match(arg)) for arg in args)
    if name in BUILTINS:
        return True
    if name == "intern":
        # intern's own commands read only intern's files, if this is intern: the one on PATH, not a file
        # inside the work tree the agent could have written
        return _real_intern(cwd)
    if name not in LOCAL_COMMANDS and name != "git":
        return False
    if not _system_program(name):
        return False
    if name == "git":
        return _git_local(args, cwd)
    if name == "find":
        return not _FIND_RUNS & set(args)
    if name == "awk":
        return _awk_options_local(args) and \
            not any(_AWK_RUNS.search(arg) for arg in args if not arg.startswith("-"))
    if name == "sed":
        return _sed_options_local(args) and \
            not any(_SED_RUNS.search(arg) for arg in args if not arg.startswith("-"))
    if name == "rg":
        return not any(_RG_RUNS.match(arg) for arg in args)
    if name == "sort":
        return not any(_SORT_RUNS.match(arg) for arg in args)
    return True


def _real_intern(cwd: Optional[str]) -> bool:
    import shutil

    found = shutil.which("intern")
    if not found:
        return False
    real = os.path.realpath(found)
    base = os.path.realpath(cwd or os.getcwd())
    return not (real == base or real.startswith(base.rstrip("/") + "/"))


def _foreign_path(value: str, cwd: Optional[str]) -> bool:
    """A file outside the work tree, or in a folder of third-party code."""
    parts = value.replace("\\", "/").split("/")
    if _FOREIGN_DIRS & set(parts):
        return True
    if not cwd:
        return value.startswith(("/", "~")) or ".." in parts
    base = os.path.realpath(cwd)
    target = os.path.realpath(os.path.join(cwd, os.path.expanduser(value)))
    return not (target == base or target.startswith(base.rstrip("/") + "/")) or \
        bool(_FOREIGN_DIRS & set(target.split("/")))


def is_outside(name: str, tool_input: Any, cwd: Optional[str] = None) -> bool:
    """Did this tool call (maybe) read content from outside the user's machine and conversation?

    Fail closed: an unknown tool, an unknown program, a command that does not parse, command
    substitution (``$(...)``, backticks, ``<(...)``), a non-local URL, or a read outside the work tree
    (or inside third-party code such as ``node_modules``) all count as outside.
    """
    if name in READ_TOOLS:
        values = [str(tool_input.get(k)) for k in _PATH_KEYS if tool_input.get(k)] if isinstance(tool_input, dict) else []
        return any(_foreign_path(value, cwd) for value in values)
    if name in LOCAL_TOOLS:
        return False
    if name != "Bash":
        return True
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else str(tool_input or "")
    if "$(" in command or "`" in command or "<(" in command or ">(" in command:
        return True
    if any(host.lower() not in _LOCAL_HOSTS for host in _URL.findall(command)):
        return True
    segments = _segments(command)
    if segments is None:
        return True
    words = {os.path.basename(word) for argv in segments for word in argv}
    if "git" in words and ({"cd", "pushd", "popd"} & {argv[0] for argv in segments if argv}):
        return True  # git would read another repository's config than the one checked
    return not all(_local_argv(argv, cwd) for argv in segments)


def _describe(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return name
    for key in ("command", *_PATH_KEYS, "url", "pattern", "query", "description"):
        if tool_input.get(key):
            return f"{name} {_short(tool_input[key], 80)}"
    return name


def last_agent_turn(path: Path, turns: int = 1) -> AgentTurn:
    """The agent's last ``turns`` turns, each ending at a human message.

    When UserPromptSubmit fires, the new prompt may or may not be in the file yet; a human message with
    no agent records after it is skipped, so either way the turn the user is reacting to is returned.
    """
    turn = AgentTurn()
    blocks: List[dict] = []  # tool_use and text blocks, newest first
    seen = 0
    cwd: Optional[str] = None
    for record in _records_backwards(path):
        cwd = cwd or (str(record["cwd"]) if isinstance(record.get("cwd"), str) else None)
        if is_human(record):
            if blocks:
                seen += 1
                if seen >= turns:
                    break
            continue
        if record.get("type") != "assistant":
            continue
        content = _content(record)
        if isinstance(content, list):
            blocks.extend(b for b in reversed(content) if isinstance(b, dict))
    for block in reversed(blocks):
        if block.get("type") == "tool_use":
            name, tool_input = str(block.get("name") or "?"), block.get("input")
            if name not in turn.tools:
                turn.tools.append(name)
            turn.steps.append(_describe(name, tool_input))
            if isinstance(tool_input, dict):
                for key in _PATH_KEYS:
                    value = tool_input.get(key)
                    if isinstance(value, str) and value and value not in turn.paths:
                        turn.paths.append(value)
            turn.outside = turn.outside or is_outside(name, tool_input, cwd)
        elif block.get("type") == "text" and str(block.get("text") or "").strip():
            turn.last_text = _short(block["text"], 200)
    return turn


def projects_root() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def safe_path(path: Optional[str]) -> Optional[Path]:
    """``path`` resolved, when it is a file under ``<claude config>/projects`` after following symlinks;
    else None. A transcript elsewhere could be any file the caller chose."""
    if not path:
        return None
    try:
        resolved = Path(os.path.realpath(Path(path).expanduser()))
        root = Path(os.path.realpath(projects_root()))
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def read_turn(path: Optional[str], turns: int = 1) -> Optional[AgentTurn]:
    """``last_agent_turn`` for a transcript under the projects folder; None when there is none to read."""
    safe = safe_path(path)
    if safe is None:
        return None
    try:
        return last_agent_turn(safe, turns)
    except OSError:
        return None


def human_text(record: dict) -> str:
    content = _content(record)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def human_messages(path: Optional[str], limit: int = 20) -> List[tuple]:
    """(text, timestamp) of the last ``limit`` human messages, newest first, from a safe transcript."""
    safe = safe_path(path)
    if safe is None:
        return []
    out: List[tuple] = []
    try:
        for record in _records_backwards(safe):
            if is_human(record):
                out.append((human_text(record), str(record.get("timestamp") or "")))
                if len(out) >= limit:
                    break
    except OSError:
        return []
    return out


_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def config_dir_expected(declared: str = "") -> bool:
    """False when ``CLAUDE_CONFIG_DIR`` points somewhere other than ``~/.claude`` and intern's config does
    not name that folder (``[claude] config_dir``): an agent could point it at transcripts it wrote."""
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    if value is None:
        return True
    real = os.path.realpath(os.path.expanduser(value))
    allowed = {os.path.realpath(os.path.expanduser("~/.claude"))}
    if declared:
        allowed.add(os.path.realpath(os.path.expanduser(declared)))
    return real in allowed


def session_transcript(transcript_path: Any, session_id: Any, cwd: Any, declared_config_dir: str = "") -> Optional[Path]:
    """The hook's transcript, only when every independent clue agrees: the session id equals
    ``CLAUDE_CODE_SESSION_ID`` (set by Claude Code in hook processes), the path is exactly
    ``<config>/projects/<cwd slug>/<session>.jsonl`` (no symlink out), and the config folder is the
    expected one. This is a defence layer, not proof: a process running as the user can write any file
    there, which is why ``intern doctor`` asks for an Edit deny rule on the projects folder."""
    if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id) or not isinstance(cwd, str):
        return None
    if os.environ.get("CLAUDE_CODE_SESSION_ID") != session_id or not config_dir_expected(declared_config_dir):
        return None
    safe = safe_path(transcript_path if isinstance(transcript_path, str) else None)
    expected = safe_path(str(projects_root() / _slug(cwd) / f"{session_id}.jsonl"))
    return safe if safe is not None and safe == expected else None


def find_transcript(session_id: Optional[str], cwd: Optional[str]) -> Optional[str]:
    """``<claude config>/projects/<cwd slug>/<session>.jsonl``, else any project folder holding that session."""
    if not session_id or not _SESSION.fullmatch(session_id):
        return None
    base = projects_root()
    if cwd:
        direct = base / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{session_id}.jsonl"
        if direct.is_file():
            return str(direct) if safe_path(str(direct)) else None
    try:
        found = next(base.glob(f"*/{session_id}.jsonl"), None)
    except OSError:
        return None
    return str(found) if found and safe_path(str(found)) else None
