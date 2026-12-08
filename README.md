# intern

Coding agents repeat their mistakes. You correct one on Monday and it makes the same mistake on Thursday,
because the correction lived in a chat that is gone. Memory tools help the agent *remember* a rule, but
remembering is not obeying: agents with a memory layer still broke 57.5% of the preferences that applied
to their task ([TellOnce, arXiv 2606.13174](https://arxiv.org/abs/2606.13174)).

intern treats every correction as a lesson and checks whether the lesson holds. Lessons are plain markdown
files you can read, edit, `git diff` and delete. It works with Claude Code (plugin), Codex CLI (hooks) and
any agent that can run a command from a hook or read `AGENTS.md`.

## How it works

1. **Capture** what went wrong: your corrections ("no, not like that", "yine olmadı"), a tool call you
   rejected, a file you put back, a command that failed three times, the agent's own friction, review
   findings.
2. **Distill** each signal into a lesson with an LLM: context, what was done, what to do instead, why, and
   the scope where it applies (paths, tools, intents). A signal from a turn that read outside content
   (web, issues, MCP) becomes an untrusted lesson that is never recalled until you approve it.
3. **Recall** only the lessons that match the work at hand, before the prompt or the tool call where they
   matter: at most 3 lessons and 600 tokens, each once per session.
4. **Measure** each lesson: how often it was shown, how often it was broken anyway (`intern report`), and,
   if you pay for it, a blind replay with and without the lesson (`intern eval`).
5. **Promote** a lesson that keeps being broken into a binding rule (a guard check before the tool call, an
   instruction), only after you approve it in your own terminal.

## Install

Python 3.9 or newer, no dependencies.

```sh
pip install intern-agent
intern --version
intern doctor          # what is missing in your agent's settings to protect intern's state
```

### Claude Code

```
/plugin marketplace add denizbarish/intern
/plugin install intern@intern
```

The plugin adds three hooks (`UserPromptSubmit`, `PreToolUse`, `Stop`), the commands
`/intern:intern <note>`, `/intern:intern-report`, `/intern:intern-rules`, `/intern:intern-eval` and
`/intern:intern-review`, a skill that tells the agent when to record a papercut or a review finding, and
the `intern` curator subagent. Ask "what do I keep correcting?" or run `/intern:intern-review`: the
subagent reads the report, distills waiting events (after asking, it costs a model call), finds duplicate
lessons, tests proposed rules against examples with `intern guard --test`, and lists the commands only you
should run (`intern approve`, `approve-rule`, `reject`, `rm`). It has no Write or Edit tool and never runs
those commands; the guard would deny them anyway. The hooks call `intern` from `PATH`, or
`python3 -m intern_agent`, so install the package as well.

### Codex CLI

Codex runs hooks from `~/.codex/hooks.json` (or `[hooks]` in `config.toml`). Add:

```json
{
  "hooks": {
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "intern hook user-prompt --agent codex", "timeout": 10}]}],
    "PreToolUse": [{"hooks": [{"type": "command", "command": "intern hook pre-tool --agent codex", "timeout": 10}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "intern hook stop --agent codex", "timeout": 10}]}]
  }
}
```

then review and trust the hooks with `/hooks` in the Codex CLI. What works and what does not, compared with
Claude Code:

- Recall before prompts and tool calls, corrections, papercuts and distill work the same.
- The guard sees shell calls and `apply_patch` edits (each file in the patch is checked). Codex documents
  no "ask" answer for a hook, so an ask becomes a deny that says why; run the command yourself if you meant
  it. Hosted tools such as web search run no hook, and the Codex docs call tool hooks "a useful guardrail,
  not a complete enforcement boundary".
- Nothing ties a Codex hook to its session file the way `CLAUDE_CODE_SESSION_ID` does for Claude Code, so a
  correction captured in Codex is never verified: its lesson waits as untrusted until `intern approve`.
- Rejected tool calls and reverted files are not detected in Codex (they come from Claude Code's
  transcript format). The Codex session file is read only for context, and its format is not a stable
  interface: when it changes, the context gets thinner, nothing else breaks.
- If you prefer no hooks at all, write the rules into `AGENTS.md` as instructions:
  `intern export --format agents --write AGENTS.md`. Instructions are not enforced; the agent may ignore them.

### Any agent

An agent with a hook or plugin system calls the same commands with `--agent generic`, which reads and
writes plain JSON:

```sh
# before a prompt: prints {"context": "..."} with the lessons that apply, or nothing
echo '{"session_id": "s1", "cwd": "/repo", "prompt": "no, use pnpm", "agent_action": "tools: Bash npm i"}' \
  | intern hook user-prompt --agent generic
# before a tool call: prints {"decision": "deny"|"ask", "reason": "..."}, or {"context": "..."}, or nothing
echo '{"session_id": "s1", "cwd": "/repo", "tool_name": "Bash", "tool_input": {"command": "git push -f"}}' \
  | intern hook pre-tool --agent generic
# at the end of a turn: starts distill in the background when events are waiting
echo '{"session_id": "s1", "cwd": "/repo"}' | intern hook stop --agent generic
```

Name shell tools `Bash` with `tool_input.command`, and file edits `Edit` or `Write` with
`tool_input.file_path`, to get the guard's checks. Your hook must treat a decision as binding and a crash
or unreadable output as "stop": the guard fails closed only if its caller does. Events can also be
recorded directly with `intern capture --gate <gate>`, which reads one JSON object on stdin:

| Gate | Fields |
|---|---|
| `user-correction` | `prompt` (required), `cwd`, `tool`, `paths`, `agent_action`, `outside` |
| `papercut` | `target`, `kind`, `happened` (required); `tried`, `expected`, `fix`, `workaround` |
| `review-finding` | `finding` (required); `reviewer`, `file`, `line`, `severity`, `fix` |
| `deferred` | `item` (required); `reason`, `by` |
| `manual` | `note` or `title` (required); `context`, `did`, `instead`, `why`, `do`, `dont`, `tools`, `intents` |

Agents that read only instruction files get the rules and lessons as text:

```sh
intern export --format agents --write AGENTS.md                 # Codex, Cursor, and others that read AGENTS.md
intern export --format claude --write CLAUDE.md                 # Claude Code without the plugin
intern export --format cursor --write .cursor/rules/intern.mdc  # Cursor project rule, alwaysApply: true
intern export --format agents --project --write AGENTS.md       # only this repository's lessons
```

The block sits between `<!-- intern:begin -->` and `<!-- intern:end -->`; running it again replaces only
that block.

## Security model and its limits

intern runs as the same OS user as the agent it watches, so on its own it cannot stop an agent that is set
on rewriting `~/.intern`. What it does:

- **Trust comes from people, not from the agent.** A lesson born in an agent session, from outside
  content, or from a signal intern cannot verify is untrusted and never recalled. `approve`, `approve-rule`,
  `reject`, `disable-rule`, `trust` and `rm` of a lesson with a rule ask you to type the id on `/dev/tty`,
  and refuse when an agent variable is set. Untrusted lesson ids are also kept in `integrity.json`, so
  deleting `untrusted: true` from a lesson file grants nothing.
- **A guard before every tool call**, fail-closed: built-in protection of intern's files, the agents'
  transcripts, settings and plugin folders, and of the commands that grant trust; then your approved rules.
- **Integrity checks** on the rules and the trust list: a change made outside intern makes the guard ask.
- **The boundary is your agent's settings.** `intern doctor` checks Claude Code's permission deny rules and
  sandbox for the files that carry trust, never writes them, and prints the JSON to add.

Known limits, in full in [docs/security.md](docs/security.md): the guard reads shell commands as text and
can be dodged by obfuscation (`int"ern"`, `cd .intern && ...`); an agent that clears its environment and
drives `intern approve` through a pseudo-terminal it controls can answer the confirmation itself (the guard
denies the obvious forms; the permission rules are what stop it); an agent with write access to
`integrity.json` and a rule file can change both consistently. Run `intern doctor` and add what it asks for.

## Commands

| Command | What it does |
|---|---|
| `intern add "<title>" [--did --instead --why --tool --path --intent --project]` | Write a lesson by hand |
| `intern list [--kind K] [--json]` | List lessons from the global and project stores |
| `intern show <id> [--json]` | Print one lesson |
| `intern rm <id> [--yes]` | Delete a lesson (asks on the terminal when it has a rule) |
| `intern capture --gate <gate> [--json]` | Record an event from stdin JSON |
| `intern distill [--since 7d] [--dry-run] [--json]` | Turn waiting events into lessons (an LLM call) |
| `intern recall [--tool-only] [--json]` | Lessons for stdin JSON `{prompt, cwd, tool, tool_input, files}` |
| `intern hook <user-prompt\|pre-tool\|stop> [--agent claude-code\|codex\|generic]` | Hook entry point |
| `intern trust [path]` | Recall this repository's `.intern/` lessons (you type the folder name) |
| `intern approve <id>` | Recall an untrusted lesson (you type the id) |
| `intern stats [--json]` | Event counts, distill outcomes, correction false positive rate |
| `intern promote <id> [--kind --tool --pattern --unless --decision --message --text]` | Propose a rule |
| `intern rules [--all] [--json]` | Proposed and active rules |
| `intern approve-rule <id>` / `reject <id>` / `disable-rule <id>` | Turn a rule on, down or off (you type the id) |
| `intern config set guard.ask allow\|ask` | `allow`: ask rules pass without a question; built-in asks and deny stay (you type the value) |
| `intern guard --test <rule> '<command or path>' [--tool T]` | Try a hook-check rule against an example |
| `intern retire [--dry-run]` / `restore <id>` | Archive lessons unbroken for 90 days / bring one back |
| `intern report [--since 30d] [--json\|--markdown]` | Exposures, violations, compliance, rule proposals |
| `intern doctor [--json]` | Check the settings that protect intern, and intern's own state |
| `intern import-review <file\|-> [--reviewer R] [--dry-run]` | Record `file:line \| severity \| finding \| fix` lines |
| `intern eval <id> [--cases N] [--budget-usd X] [--dry-run] [--yes]` | Blind replay with and without the lesson (paid) |
| `intern import --from-markdown <path> [--source S] [--direct] [--dry-run]` | Import lessons kept in markdown |
| `intern export [--agents-md \| --format agents\|claude\|cursor] [--project] [--write PATH]` | Rules and lessons as an instruction block |

## Where things live

| Path | What |
|---|---|
| `~/.intern/` (or `$INTERN_HOME`) | Global lessons (`lessons/`), events, rules, `config.toml`; folders are mode 0700 |
| `<repo>/.intern/` | One repository's lessons (`intern add --project`); recalled only after `intern trust` |
| `events.jsonl` | Append-only raw signals; secrets, e-mail, card and phone numbers masked before writing |
| `stats.jsonl` | Every count: distill decisions, exposures, violations, blocked calls |
| `rules/`, `rules.cache` | Rule files and the active hook-check rules the guard reads |
| `integrity.json`, `trusted_projects.json` | The record of what a person approved and trusted |
| `sessions/` | Per session: lessons shown, transcript scan state, files the agent changed (removed after 7 days) |
| `archive/`, `evals.jsonl`, `distill.log` | Retired lessons, eval results, the background distill log |

The lesson file format is in [docs/lessons-format.md](docs/lessons-format.md), the modules and data flow
in [docs/architecture.md](docs/architecture.md). Settings (`config.toml`, every key optional) are listed
in `intern_agent/config.py`; `INTERN_LLM_CMD` overrides the distill command, which by default runs
`claude -p` with no tools, MCP servers, skills or settings files.

## Roadmap

All four stages of the design are done: the store and CLI (0), capture, distill and recall for Claude Code
(1), counters, rules, guard and report (2), implicit signals, review findings, eval and import (3), and
Codex, generic and `AGENTS.md` agents (4). Ideas for later, not promises:

- Verified corrections for Codex, if Codex exposes a session id to hook processes.
- Rejected calls and reverts for Codex from its approval events.
- A `lint` and `test` rule kind that writes the check into the project, with approval.
- Lessons shared across a team through a reviewed, signed file instead of a cloned `.intern/`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). In short: standard library only, Python 3.9, tests with
`python3 -m unittest discover -s tests`, and every change that touches trust gets a test that tries to
get around it.

## License

MIT
