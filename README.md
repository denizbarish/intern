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

Stage 0 of 4: the lesson store and a command line to add, list, show and remove lessons. Capture hooks,
recall and measurement come next; see the [roadmap](#roadmap).

## Install

Python 3.9 or newer, no dependencies.

```sh
pip install intern-agent
intern --version
```

## Use

```sh
intern add "Read the exit code before pushing" \
  --did "npm test | tail -5 && git push" \
  --instead "set -o pipefail, or read the exit code separately" \
  --why "the pipe returns tail's exit code, so a failing test suite still pushes" \
  --tool Bash --intent git,deploy

intern list
intern show L-7f3a2c
intern rm L-7f3a2c
```

A lesson on disk (`~/.intern/lessons/L-7f3a2c.md`):

```markdown
---
id: "L-7f3a2c"
title: "Read the exit code before pushing"
kind: "soft"
source: ["manual"]
scope: {"project": "*", "tools": ["Bash"], "paths": [], "intents": ["git", "deploy"]}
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

## Where things live

| Path | What |
|---|---|
| `~/.intern/` (or `$INTERN_HOME`) | Global lessons, the event log, `config.toml` |
| `<repo>/.intern/` | Lessons for one repository (`intern add --project`). Local only: add `.intern/` to `.gitignore` |
| `events.jsonl` | Append-only log of raw signals; secrets, e-mail addresses, card and phone numbers are masked before writing |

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
  issue text the agent read: that is how memory gets poisoned.
- Binding rules need approval; soft lessons do not.
- Recall is scoped and budgeted: at most a few lessons per turn, within a token budget.

## License

MIT
