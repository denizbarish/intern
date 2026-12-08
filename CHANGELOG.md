# Changelog

All notable changes to intern. Versions follow [Semantic Versioning](https://semver.org/); before 1.0 a
minor version may change the lesson or event format (each change ships with a migration in `migrate.py`).

## 0.2.1 (2026-12-08)

### Fixed
- `guard.ask = "allow"` no longer waives built-in asks (a command intern cannot read, `$'...'` quoting,
  intern named inside a command substitution, a folder intern protects, a patch whose targets are
  unknown). These are cases where intern cannot tell whether the call touches its own state, so they
  always go to a person. `allow` now only lets ask rules through.

## 0.2.0 (2026-12-08)

### Added
- `guard.ask` in `config.toml`: `"allow"` lets a built-in ask (an unreadable command, a folder intern
  protects) and an ask rule through. Deny rules still run, and asks about rules that could not be checked
  (unreadable or changed rule files, input too long, a pattern that does not compile) stay. The default,
  `"ask"`, is unchanged.
- `intern config set guard.ask allow|ask` changes it. Like `approve`, it asks a person on /dev/tty to
  type the value, refuses inside an agent session, and the guard denies it from an agent's shell.

## 0.1.0 (2026-11-28)

Stage 4: a second agent, exports for agents without hooks, and the open source release.

### Added
- Agent adapters (`intern_agent/adapters/`): `claude-code` (the default, unchanged behaviour), `codex`
  and `generic`. `intern hook <event> --agent codex|generic` converts the agent's hook input and output.
- Codex CLI support through Codex hooks (`UserPromptSubmit`, `PreToolUse`, `Stop`): recall, corrections,
  and the guard on shell calls and `apply_patch` edits. Codex cannot "ask", so the guard's ask becomes a
  deny that says why. Codex rollout files are read for context only; corrections from Codex wait as
  untrusted until `intern approve`.
- `intern export --format agents|claude|cursor` and `--project`; the cursor format writes
  `.cursor/rules/intern.mdc` with `alwaysApply: true` frontmatter.
- The `intern` curator subagent for Claude Code (`plugins/claude-code/agents/intern.md`) and the
  `/intern:intern-review` command that calls it.
- Docs: `docs/architecture.md`, `docs/security.md`, `docs/lessons-format.md`, `CONTRIBUTING.md`.
- CI installs the wheel and runs `intern --version` and `intern doctor --json`.

### Changed
- Implicit corrections from file changes are trusted only when the prompt itself is a correction and no
  background command of the agent may still be running; an edit that is not a revert needs a correcting
  prompt, a revert needs a short or correcting one. The prompt hook first records the agent's edits from
  a turn stopped with Esc (no Stop ran), so they are not taken for the user's.
- Rejected tool calls: only the reason the user typed is the user's; the rejected call reaches distill
  inside the untrusted agent tags, a rejection with no reason is untrusted, outside content read earlier
  in the session stays attached to later rejections, and "no" to `ExitPlanMode` or `AskUserQuestion`
  is not a rejection.
- Repeated failures count the same command with the same error; a success in between starts again.
- `git status/diff/log/show/blame/rev-parse/ls-files` count as local only while the git config they read
  names no program (diff.external, textconv, pager, fsmonitor, hooksPath, filters, gpg) and includes no
  other file; diff, log and show also need `--no-ext-diff`.
- `intern export` reads trusted stores only (an untrusted repository's `.intern/` was exported before).
- `intern import-review` records each (file, line, finding) once; a location that is not a path gives
  `file: null`; backticks are removed; more severity words (bloklayıcı, düzeltilmeli, öneri) and
  leading marks or emoji are accepted.
- `intern eval`: the run stops before a call that, at the cost of the last one, would pass the budget;
  a NaN or negative budget is refused; an answer that names the lesson makes the case `unclear` for both
  arms; unclear counts are reported per arm; "few cases" looks at the arm with fewer judged cases.

## 0.0.1 (2026-11-28)

Stages 0 to 3, unreleased on PyPI.

### Stage 0: lesson store and CLI
- Lessons as markdown files with frontmatter in `~/.intern/lessons/` and a project's `.intern/lessons/`.
- `intern add`, `list`, `show`, `rm`.

### Stage 1: capture, distill and recall
- Capture gates: user corrections (UserPromptSubmit, Turkish and English detection) and papercuts.
- `intern distill`: an LLM turns events into lessons, with masking of secrets and prompt-injection fences.
- Recall on UserPromptSubmit and PreToolUse, scored by tool, path, intent and text; the Claude Code plugin.

### Stage 2: counting and rules
- Exposure and violation counters, compliance per lesson, `intern report`.
- `intern promote` proposes a rule; `approve-rule`, `reject`, `disable-rule` need a person at a terminal.
- `intern guard`: hook-check rules and built-in protection on PreToolUse, fail-closed.
- `intern export --agents-md` and `intern doctor`.

### Stage 3: more gates, eval, import
- Implicit corrections: rejected tool calls, reverted files, repeated failing commands.
- Review findings (`intern import-review`), deferred items.
- `intern eval`: a blind A/B replay of a lesson's own mistakes, with a budget.
- `intern import --from-markdown` for notes kept elsewhere.
