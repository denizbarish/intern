# Lesson file format

A lesson is one file, `lessons/<id>.md`, in the global store (`~/.intern/lessons/`) or a repository's
store (`<repo>/.intern/lessons/`). The frontmatter holds the fields tools read; the body holds the text
for people. intern writes the body from the fields and parses it back by its labels, so you can edit
either part and the lesson stays one file.

```markdown
---
id: "L-7f3a2c"
title: "Read the exit code before pushing"
kind: "soft"
source: ["user-correction"]
scope: {"project": "*", "tools": ["Bash:git push"], "paths": [], "intents": ["git", "deploy"]}
evidence: [{"event": "E-19a2c4b7d0"}]
created: "2026-11-28"
refreshed: "2026-11-28"
stats: {"exposures": 6, "violations": 2}
category: "deploy"
---
**Context:** pushing after running the tests
**Did:** npm test | tail -5 && git push
**Instead:** set -o pipefail, or read the exit code separately
**Why:** the pipe returns tail's exit code, so a failing test suite still pushes
**Do:** `set -o pipefail; npm test | tail -5 && git push`
**Don't:** `npm test | tail -5 && git push`
```

The frontmatter is one `key: <JSON value>` per line: valid YAML, read here with the standard library.

## Fields

| Field | Type | Meaning |
|---|---|---|
| `id` | `L-` and 6 to 32 hex digits | Stable id, also the file name |
| `title` | string | The rule in one line, in plain words |
| `kind` | `soft`, `rule-proposed`, `rule` | Recalled as context; a rule is proposed for it; a rule is active |
| `source` | list of `user-correction`, `implicit-correction`, `papercut`, `review-finding`, `deferred`, `manual` | Where the evidence came from |
| `scope.project` | string, `*` for all | The repository folder name it applies to |
| `scope.tools` | list | `Bash`, `Edit`, ...; `Bash:git push` also needs the command to contain `git push` |
| `scope.paths` | list of globs | `src/**/*.ts`; matched against the files in play |
| `scope.intents` | list of words | `git`, `deploy`, `migration`, `ui`; matched against the prompt |
| `evidence` | list of `{"event": "E-..."}` | The events in `events.jsonl` this lesson was made from |
| `created`, `refreshed` | ISO date | Born; last time real evidence touched it (drives the time weight) |
| `stats` | `{"exposures", "violations"}` | A snapshot distill rewrites from `stats.jsonl`; the log is the truth |
| `untrusted` | `true` or absent | Not recalled or exported until `intern approve <id>` |
| `category` | string, optional | `security`, `data-loss`, `outbound` or `deploy` lower the promotion bar to 1 |

Body labels: `**Context:**`, `**Did:**`, `**Instead:**`, `**Why:**`, `**Do:**`, `**Don't:**`. Text before
the first label is kept as notes.

## Trust

`untrusted: true` is not the only record. When a lesson is saved as untrusted its id is also added to
`held` in `integrity.json`; recall and export skip a held id until it is in `approved`, which only
`intern approve` (a person typing the id on the terminal) adds. Removing the line from the file changes
nothing.

## Rules

A rule is a separate file, `rules/R-<hex>.md`, linked to its lesson by `lesson:`. Kinds: `hook-check`
(tool, `pattern` and optional `unless` regexes, `ask` or `deny`, a message), `instruction` (one line for
`AGENTS.md` and recall), and `lint`, `test`, `skill-patch` (text only for now). Status: `proposed`,
`active`, `disabled`, `rejected`. Only `intern approve-rule` makes a rule active.

## Events

`events.jsonl` holds one JSON object per line: `id` (`E-...`), `ts`, `gate`, the gate's fields (see the
README's "Any agent" table), `project`, `session`, `tool`, `paths`, `agent_action` (what the agent did,
as observed), and `provenance`: `outside` (the turn read outside content), `verified` (the text is a human
message of the session's own transcript), `checked` (the turn was read), `agent` (written from an agent
session) and `untrusted` (why the capture already knew the event cannot be trusted).
