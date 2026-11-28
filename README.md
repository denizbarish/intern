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

Stage 3 of 4: corrections, papercuts, review findings and implicit signals (a tool call you rejected, a
change you undid, the same command failing three times) are captured, `distill` turns them into lessons
at the end of a turn, and Claude Code hooks recall the lessons that apply. Every recall counts as an
exposure and every repeat of a mistake as a violation; a lesson broken often enough is proposed as a
binding rule, which runs only after you approve it. `intern report` shows whether lessons hold, and
`intern eval` replays a lesson's mistakes with and without it. Markdown notes you already keep can be
imported. Other agents come next; see the [roadmap](#roadmap).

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

The plugin adds three hooks (`UserPromptSubmit`, `PreToolUse`, `Stop`), the `/intern:intern <note>`,
`/intern:intern-report`, `/intern:intern-rules` and `/intern:intern-eval` commands, and a skill that tells
the agent when to record a papercut, a review finding or a deferred suggestion, and how to present a rule
proposal (it never approves one itself). The hooks call `intern` from `PATH`, or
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

### More capture gates

- **Implicit corrections**, from signals the agent cannot fake by typing. The `Stop` hook reads the new
  part of the session's own transcript (from where the last Stop stopped, at most 2 MB back) for tool calls
  you rejected at the permission prompt (with the reason you typed, if any). It also notes the files the
  agent changed with Edit or Write and their sha256 before and after. When your next prompt arrives and
  one of those files is back to its pre-agent content, or changed and your prompt is short or reads like a
  correction, that is an `implicit-correction` event. At most 20 files of at most 2 MB are hashed.
- **Repeated failures.** The same Bash command failing three times in a session becomes a papercut of
  kind `repeated-failure`. The command and its output are the agent's own text, so the lesson waits as
  untrusted for `intern approve`.
- **Review findings.** A reviewer's findings, one event each, either as JSON or from a report in the
  `file:line | severity | finding | fix` line format (Turkish severities such as `yüksek` work too). The
  same kind of finding coming back is a violation of the lesson it formed: the measure of "fix a
  recurring finding at its source".

  ```sh
  intern capture --gate review-finding <<'JSON'
  {"reviewer": "code-reviewer", "file": "src/users.ts", "line": 42, "severity": "high",
   "finding": "N+1 query inside the loop", "fix": "load the users in one query"}
  JSON
  intern import-review review.md --reviewer security     # --dry-run lists what it found
  ```

- **Deferred suggestions.** `intern capture --gate deferred` with `{"item": "...", "reason": "...",
  "by": "..."}` records a suggestion that went to a backlog instead of being done. It never becomes a
  lesson; `intern report` counts the backlog, its age and the items deferred more than once.

### Eval: does a lesson change what the agent does?

```sh
intern eval L-971b3d --dry-run          # cases and model calls; calls nothing
intern eval L-971b3d --cases 8 --budget-usd 0.50
```

Each case is the situation just before one of the lesson's own mistakes (the lesson's context, the tool
and files, the agent's earlier steps). It is asked twice, without the lesson and with it as recall would
show it, and a judge gets both answers as A and B, in random order and without knowing which had the
lesson, and says whether each repeated the mistake. The result is the repeat rate per arm, the
difference and 95% intervals, saved to `evals.jsonl`; `intern report` shows the newest per lesson.

**Every case is three paid model calls.** The run asks before spending (`--yes` skips the question),
reads `total_cost_usd` from `claude -p --output-format json` and stops before the call that would pass the
budget. A command that reports no cost cannot be held to the budget; the result says so. With fewer than
10 cases the intervals are wide: read the result as a hint. These are repair cases (the same situation
again), not new tasks.

### Import notes you already keep

```sh
intern import --from-markdown ~/notes/lessons --dry-run   # what would come in, and what is skipped
intern import --from-markdown ~/notes/lessons             # events; the next distill writes the lessons
intern import --from-markdown ~/notes/push.md --direct    # write the lessons now, fields mapped as is
```

Two shapes are read: memory files with frontmatter (`name`, `description`, `type` or `metadata.type`;
only `feedback`, `lesson`, `rule` and `papercut` files), and free markdown with `**Why:**` or
`**How to apply:**` labels. Anything else is skipped, and so is a file imported before. Run from inside an
agent session, the imported lessons stay untrusted until `intern approve`.

### Counting, rules and approval

- **Exposure.** Each lesson a hook puts into context is one `exposure` line in `stats.jsonl`.
- **Violation.** When distill links a new event to an existing lesson, the mistake happened again: one
  `violation` line, with `exposed: true` when the lesson had been shown in that session. Shown and still
  broken is what compliance measures: `1 - exposed violations / exposures`.
- **Proposal.** After 2 violations (1 for `security`, `data-loss`, `outbound` and `deploy` lessons, by
  category or intent) the lesson becomes `rule-proposed` and a rule draft is written to `rules/`. The draft
  comes from the distill LLM (`hook-check`: tool, regex, ask or deny, message; or a one-line
  `instruction`), else an instruction made from the lesson. Every regex must compile, be at most 300
  characters, have no shape that backtracks badly (a repeat inside a repeat, overlapping alternatives under
a repeat) and finish within 50 ms on hostile 50 KB inputs built from its own literals, tested in a child
process. Rule files that fail these checks when loaded are skipped and the guard asks instead. Violations from
  untrusted events never count toward a proposal. Propose one yourself with
  `intern promote <lesson> --tool Bash --pattern '...' [--unless '...'] --decision ask`.
- **Approval.** Only you turn a rule on. `approve`, `approve-rule`, `reject`, `disable-rule` and `trust`
  open `/dev/tty` and ask you to type the id (the folder name for `trust`). There is no `--yes`. They
  refuse when no terminal can be opened, and when any agent variable is set, even to an empty value
  (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CODEX_SANDBOX`, `GEMINI_CLI`). This is a speed bump; the
  boundary is the Claude Code permissions that `intern doctor` recommends (see Security below).

  ```sh
  intern rules                      # proposed and active rules (--all for the rest)
  intern approve-rule R-d9decb      # turn it on; type R-d9decb to confirm
  intern reject R-d9decb            # turn it down; this lesson is not proposed again
  intern disable-rule R-d9decb      # turn an active rule off
  intern guard --test R-d9decb 'cat log | tail -5 && git push'
  ```

  `intern rm <lesson>` also turns off that lesson's rules; when it has an active or proposed rule, it asks
  you to type the lesson id on the terminal first, ignores `--yes`, and removes nothing without it.

- **Guard.** Before every tool call the hook checks the active `hook-check` rules (from `rules.cache`)
  against the tool input. A Bash command (and any `mcp__*` tool whose name contains bash, shell, exec,
  run or terminal) is split into simple commands at `;`, `&&`, `||`, `|` and newlines, with comments
  removed, and each is checked on its own; `unless` only counts in the same simple command
  (`git push` unless `--dry-run`). Edit and Write are checked on the file path and new text; a `*` rule
  sees only the command or the file path. A match returns `permissionDecision` `ask` or `deny` with the
  reason `intern rule R-...: <message> (lesson L-...)` and writes a `blocked` line. Input over 50,000
  characters, a broken cache, a rule file that does not load and a guard error all ask. Without a match,
  recall runs as before. Rule hits are counted from `stats.jsonl`, not stored in rule files.
- **Retirement.** A soft lesson shown at least once and unbroken for 90 days moves to `archive/` at the
  end of distill (`intern retire --dry-run` to preview, `intern restore <id>` to bring one back). Rules do
  not retire; disable them.

```
$ intern report
Lessons: 2 (soft 1, rule-proposed 1, rule 0). Rules: proposed 1, active 0, disabled 0, rejected 0
Exposures 9, violations 2 (1 after being shown), blocked 0
Repeat rate: 50% of 4 real events. Correction false positive rate: 20%

Lesson    Kind           Exp  Viol  Shown+viol  Comply  Blocked  Last seen   Title
L-971b3d  rule-proposed  6    2     1           83%     0        2026-11-28  Read the exit code before pushing
L-bfe458  soft           3    0     0           100%    0        2026-11-28  Keep migrations reversible

Most broken:
  L-971b3d x2  Read the exit code before pushing

Rule proposals (run these yourself):
  R-d9decb (lesson L-971b3d): ask Bash /\bgit\s+push\b/ unless /--dry-run/: Read the exit code ...
```

`intern report --since 30d`, `--json` and `--markdown` change the window and the format.

`intern export --agents-md` prints a block of active rules and the most exposed soft and proposed lessons
for agents without hooks; `--write AGENTS.md` puts it between `<!-- intern:begin -->` and
`<!-- intern:end -->`, replacing only that block. It refuses a symlink and a file whose markers are not
one begin followed by one end.

### Security

intern runs as the same OS user as the agent it watches. Nothing intern does on its own can stop an agent
that is set on rewriting `~/.intern`: the guard's built-in rules and the terminal confirmation are speed
bumps, and the integrity check catches ordinary or accidental edits. The boundary is Claude Code's own
settings. `intern doctor` checks them, never writes them, prints the JSON to add, and exits 1 when
something is missing:

```
$ intern doctor
intern doctor

FAIL  permissions.deny lacks Edit(~/.intern/**)
FAIL  permissions.deny lacks Edit(~/.claude/projects/**)
FAIL  permissions.deny lacks Edit(~/.claude/settings*.json)
note  the Bash sandbox is off: shell writes to intern's files are stopped only by intern's own guard rules (a speed bump). ...

Add to ~/.claude/settings.json (intern never writes it):
{
  "permissions": {
    "deny": [
      "Edit(~/.intern/**)",
      "Edit(~/.claude/projects/**)",
      "Edit(~/.claude/settings*.json)"
    ]
  }
}

intern's own guard and terminal checks are speed bumps; these settings are the boundary.
```

`Edit(...)` rules cover Write, MultiEdit and NotebookEdit too; Claude Code never matches `Write(path)`
rules, so doctor does not suggest them. With the sandbox on, doctor also wants `~/.intern` and
`~/.claude/projects` in `sandbox.filesystem.denyWrite`, which is what stops shell commands.

Layers inside intern, always on:

- **Built-in guard rules.** The file tools may not write under `~/.intern` (or `INTERN_HOME`), a project's
  `.intern/`, `~/.claude/projects` or `~/.claude/settings*.json`, symlinks included. A Bash command that
  writes to those paths or names `rules.cache`, `tools.cache`, `integrity.json` or
  `trusted_projects.json`, runs `intern approve|approve-rule|reject|disable-rule|trust|rm`, or runs intern
  with `env -u`, `env -i`, `unset`, `script` or `INTERN_DISTILLING=`, `INTERN_HOME=` or
  `CLAUDE_CONFIG_DIR=` is denied with "run this yourself in a separate terminal". Bash detection is
  text-based: it stops the obvious routes, not an obfuscated one.
- **Integrity.** `integrity.json` records each active rule's sha256, the sha256 of each enforced
  `rules.cache` entry, the trust list's sha256 and the lessons you approved. A cache entry that was
  edited, removed or added is rebuilt from the rule files; when those differ from the record as well, the
  guard asks. When the live state differs, the guard asks before every shell and edit call
  ("intern state changed outside intern; run `intern doctor`"), and recall shows only lessons you
  approved or that came from a verified correction. The agent can rewrite this file too.
- **Verified corrections.** A correction is trusted only when the hook's `transcript_path` is the
  session's own transcript (`~/.claude/projects/<cwd>/<session>.jsonl`, the session taken from
  `CLAUDE_CODE_SESSION_ID`) and the prompt is its last human message. With `CLAUDE_CONFIG_DIR` changed
  and not declared in `config.toml` (`[claude] config_dir`), nothing is verified. This is a defence
  layer: an agent that can write the transcript folder can forge one, which is why doctor asks to deny it.
- Store folders are mode 0700; the distill prompt quotes agent text in separate tags as observed
  behaviour, never as instructions.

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

[promote]
threshold = 2
critical_threshold = 1
critical_categories = ["security", "data-loss", "outbound", "deploy"]

[retire]
days = 90

[eval]
command = ""               # "" means INTERN_LLM_CMD or [distill] command
judge_command = ""         # "" means the same command as the answers
cases = 5
budget_usd = 1.0
timeout_seconds = 300

[claude]
config_dir = ""            # set when CLAUDE_CONFIG_DIR is not ~/.claude, or corrections are never verified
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
| `stats.jsonl` | The single source of every count: what distill decided per event, exposures, violations, blocked calls, rule decisions. The `stats` in a lesson file and `hits` in a rule file are snapshots distill rewrites from it |
| `rules/` | Rule files (`R-*.md`): kind, tool, pattern, unless, decision, message, status, approval time |
| `rules.cache` | The active hook-check rules, for the PreToolUse hook; rebuilt when a rule file is newer |
| `archive/` | Retired lessons; `intern restore <id>` moves one back |
| `state.json` | How far distill has read the event log |
| `sessions/` | Per Claude Code session: lessons already shown, where the Stop hook stopped reading the transcript and the failing-command counts (`.scan.json`), the files the agent changed with their sha256 (`.edits.jsonl`); files older than 7 days are removed |
| `evals.jsonl` | `intern eval` results, one line per run |

## Roadmap

| Stage | Adds |
|---|---|
| 0 | Store, schema, `add` / `list` / `show` / `rm` |
| 1 | Capture hooks (corrections, agent friction), `distill` at session end, `recall` for Claude Code |
| 2 | Exposure and violation counters, `promote`, `guard` (binding checks), approval, retirement, `report`, `export --agents-md` (done) |
| 3 | Review findings, implicit signals (rejected tool calls, reverts, repeated failures), deferred backlog, `eval` (blind replay with and without a lesson), `import --from-markdown` (done) |
| 4 | Codex and other `AGENTS.md` agents (adapter, on top of `export --agents-md`) |

## Design rules

- A lesson is born only from your messages, tool results and review findings, never from web pages, mail or
  issue text the agent read: that is how memory gets poisoned. An event from a turn that read such content
  is marked, and a lesson made from it is stored as `untrusted` and never recalled. Session text goes to the
  distill LLM inside randomly named tags, as data to judge, not instructions.
- A repository cannot bring its own lessons: a committed `.intern/` in a cloned repository is listed by
  `intern list` but not recalled until you run `intern trust` there.
- The agent can run `intern` itself, so nothing it could type counts as proof. A correction is trusted only
  when its text is a human message of the session transcript (found under `~/.claude/projects` or
  `$CLAUDE_CONFIG_DIR/projects` only, symlinks resolved). A papercut, a `capture` or an `intern add` run
  inside an agent session is stored as `untrusted` until you run `intern approve <id>` in your own
  terminal. Bash calls count as reading outside content unless every command in them is on a short list
  of local programs, with no option that loads a script or runs another program (`sed -f`, `awk -f`,
  `rg --pre`, `sort --compress-program`, `find -exec`), no prefix assignment other than `LANG`, `LC_*`,
  `TZ`, `NO_COLOR`, `CI`, `FORCE_COLOR` and `PYTHONDONTWRITEBYTECODE`, and for git only read-only
  subcommands that run no hooks or filters (`status`, `diff`, `log`, `show`, `rev-parse`, `ls-files`,
  `blame`, `branch --list`, `tag --list`).
- Binding rules need your approval; soft lessons do not. `approve`, `trust`, `approve-rule`, `reject` and
  `disable-rule` refuse inside an agent session.
- Recall is scoped and budgeted: at most a few lessons per turn, within a token budget.

## License

MIT
