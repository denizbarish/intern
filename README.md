# intern

Coding agents repeat their mistakes. You correct one on Monday and it makes the same mistake on Thursday,
because the correction lived in a chat that is gone. Memory tools help the agent *remember* a rule, but
remembering is not obeying: agents with a memory layer still broke 57.5% of the preferences that applied
to their task ([TellOnce, arXiv 2606.13174](https://arxiv.org/abs/2606.13174)).

intern treats every correction as a lesson and checks whether the lesson holds:

1. **Capture** what went wrong: your corrections ("no, not like that", "again?"), the agent's own friction
   (a flag the tool rejects, a command that fails silently), review findings.
2. **Distill** each signal into a lesson: context, what was done, what to do instead, why, a good and a bad
   example, and the scope where it applies (paths, tools, intents).
3. **Recall** only the lessons that match the work at hand, at the moment they matter. No dumping every rule
   into every session.
4. **Measure** each lesson: how often it applied, how often it was broken anyway.
5. **Promote** a lesson that keeps being broken into a binding check (a hook, a lint rule, a test), with your
   approval. A rule nobody approved never lands.

Lessons are plain markdown files you can read, edit, `git diff` and delete. Nothing is hidden.

## Status

Stage 1 of 4: corrections and papercuts are captured, `distill` turns them into lessons at the end of a
turn, and Claude Code hooks recall the lessons that apply. Exposure and violation counters, binding rules
and reports come next; see the [roadmap](#roadmap).

## Install

Python 3.9 or newer, no dependencies.

```sh
pip install intern-agent
intern --version
```

### Claude Code

Inside Claude Code:

```
/plugin marketplace add denizbarish/intern
/plugin install intern@intern
```

(Claude Code 2.1.275 or later also takes the one-step form `/plugin install intern --marketplace denizbarish/intern`.)

The plugin adds three hooks (`UserPromptSubmit`, `PreToolUse`, `Stop`), the `/intern:intern <note>` command
and a skill that tells the agent when to record a papercut. The hooks call `intern` from `PATH`, or
`python3 -m intern_agent` when the command is not on `PATH`, so install the package as well.

Without the plugin, add the hooks to `~/.claude/settings.json` yourself:

```json
{
  "hooks": {
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "intern", "args": ["hook", "user-prompt"], "timeout": 10}]}],
    "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "intern", "args": ["hook", "pre-tool"], "timeout": 10}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "intern", "args": ["hook", "stop"], "timeout": 10}]}]
  }
}
```

## Use

```sh
intern add "Read the exit code before pushing" \
  --did "npm test | tail -5 && git push" \
  --instead "set -o pipefail, or read the exit code separately" \
  --why "the pipe returns tail's exit code, so a failing test suite still pushes" \
  --tool Bash:git\ push --intent git,deploy

intern list
intern show L-7f3a2c
intern rm L-7f3a2c
intern trust            # recall the lessons in this repository's .intern/
intern approve L-7f3a2c # recall a lesson stored as untrusted
```

A lesson on disk (`~/.intern/lessons/L-7f3a2c.md`):

```markdown
---
id: "L-7f3a2c"
title: "Read the exit code before pushing"
kind: "soft"
source: ["manual"]
scope: {"project": "*", "tools": ["Bash:git push"], "paths": [], "intents": ["git", "deploy"]}
evidence: [{"event": "E-19a2c4b7d0"}]
created: "2026-11-28"
refreshed: "2026-11-28"
stats: {"exposures": 0, "violations": 0}
---
**Did:** npm test | tail -5 && git push
**Instead:** set -o pipefail, or read the exit code separately
**Why:** the pipe returns tail's exit code, so a failing test suite still pushes
```

The frontmatter is one `key: <JSON>` per line: valid YAML, readable by any YAML tool, and parsed here with
the standard library alone.

### How lessons are made

1. **Capture.** The prompt hook matches your message against correction patterns in English and Turkish
   ("no, use...", "that's wrong", "still broken", "yine olmadı", "hâlâ olmuyor", "bunu söylemiştim").
   A match writes a *candidate* event with your message and a summary of the agent's last turn, read from
   the end of the session transcript. Text in code blocks and quotes does not count. The agent records its
   own friction with `intern capture --gate papercut` (the plugin's skill says when); you can record a note
   with `intern capture --gate manual`.
2. **Distill.** At the end of a turn the `Stop` hook starts `intern distill` in the background when new
   candidates are waiting. It asks an LLM, per candidate, whether it is a real mistake, whether an
   existing lesson covers it, and for the lesson. A papercut with a fix and a note with an "instead" become
   lessons without an LLM call. Run it by hand with `intern distill [--since 7d] [--dry-run]`.
3. **Recall.** Before each prompt and tool call the hooks add at most 3 matching lessons (600 tokens) to the
   agent's context, each lesson once per session. Matching is by scope (path glob, tool, intent words,
   project) times BM25 text similarity times a time weight with a one year half-life.
4. **Check.** `intern stats` shows events per gate, what distill decided, and the false positive rate of
   the correction patterns (candidates the LLM rejected).

### Settings

`~/.intern/config.toml`, every key optional:

```toml
[recall]
max_lessons = 3
token_budget = 600         # about 4 characters per token
min_title_overlap = 0.5    # share of a lesson title's words a prompt must contain when no scope matches

[decay]
half_life_days = 365

[distill]
command = "claude -p --model haiku --output-format json --no-session-persistence --tools \"\" --strict-mcp-config --setting-sources \"\" --disable-slash-commands"
timeout_seconds = 300
batch_size = 8

[detect]
languages = ["en", "tr"]
```

`INTERN_LLM_CMD` overrides `[distill] command`. Any command that reads the prompt on stdin and prints a JSON
object works. The prompt quotes session text, so the default runs the model bare: no tools (`--tools ""`), no
MCP servers (`--strict-mcp-config`), no skills or slash commands (`--disable-slash-commands`), and no
settings files (`--setting-sources ""`), which keeps your hooks and plugins out of the distill call.

## Where things live

| Path | What |
|---|---|
| `~/.intern/` (or `$INTERN_HOME`) | Global lessons, the event log, `config.toml` |
| `<repo>/.intern/` | Lessons for one repository (`intern add --project`). Local only: add `.intern/` to `.gitignore`. Recalled only when the repository is in `trusted_projects.json` |
| `trusted_projects.json` | Repositories whose `.intern/` may be recalled: the ones where intern created it, plus any you add with `intern trust` |
| `tools.cache` | Tool names the store's lessons are scoped to; lets the PreToolUse hook skip most tool calls cheaply |
| `events.jsonl` | Append-only log of raw signals; secrets, e-mail addresses, card and phone numbers are masked before writing |
| `stats.jsonl` | What distill decided for each event (lesson, duplicate, rejected) |
| `state.json` | How far distill has read the event log |
| `sessions/` | Lessons already shown per Claude Code session; files older than 7 days are removed |

## Roadmap

| Stage | Adds |
|---|---|
| 0 | Store, schema, `add` / `list` / `show` / `rm` |
| 1 | Capture hooks (corrections, agent friction), `distill` at session end, `recall` for Claude Code |
| 2 | Exposure and violation counters, `promote`, `guard` (binding checks), `report` |
| 3 | Review findings and implicit signals (reverts, rejected tool calls), `eval` (replay with and without a lesson) |
| 4 | Codex and other `AGENTS.md` agents, `export --agents-md` |

## Design rules

- A lesson is born only from your messages, tool results and review findings, never from web pages, mail or
  issue text the agent read: that is how memory gets poisoned. An event from a turn that read such content
  is marked, and a lesson made from it is stored as `untrusted` and never recalled. Session text goes to the
  distill LLM inside randomly named tags, as data to judge, not instructions.
- A repository cannot bring its own lessons: a committed `.intern/` in a cloned repository is listed by
  `intern list` but not recalled until you run `intern trust` there.
- A papercut the agent reports is checked against the session transcript (`CLAUDE_CODE_SESSION_ID`).
  When intern cannot read that turn, the lesson is stored as `untrusted` until you run `intern approve <id>`.
- Binding rules need approval; soft lessons do not.
- Recall is scoped and budgeted: at most a few lessons per turn, within a token budget.

## License

MIT
