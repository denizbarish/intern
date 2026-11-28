# Security

## Threat model

intern watches a coding agent and turns its corrected mistakes into lessons that are put back into the
agent's context, and into rules that can stop its tool calls. That makes intern's state a target:

1. **Memory poisoning.** Text the agent read (a web page, an issue, an MCP result, a cloned repository)
   tries to become a lesson, which is then recalled as if the user had said it.
2. **Self-approval.** The agent, or something steering it, approves its own untrusted lesson, turns a
   rule off, or trusts a repository's `.intern/`.
3. **Tampering.** The agent edits lesson, rule, cache or integrity files, its own transcript, or the agent
   settings that run intern's hooks.
4. **Guard bypass.** A tool call the active rules should stop gets through.
5. **Cost and leaks.** Distill and eval call a model with session text; secrets in that text leave the
   machine.

The agent runs as the same OS user as intern. intern alone cannot be a boundary against it; the
boundary is the agent's own permission and sandbox settings. intern adds layers that make the attacks
above visible or awkward, and `intern doctor` tells you which settings close them.

## What intern promises

- A lesson is recalled or exported only when it came from a source the agent cannot write by talking (a
  human message of the session's own Claude Code transcript, a rejection reason the user typed, a
  correcting prompt after a file change with no background command running) or a person approved it on
  the terminal. Everything else is untrusted, and the untrusted ids are kept in `integrity.json`
  (`held`) as well as in the lesson file.
- A turn that read outside content marks its events; lessons from them are untrusted. Bash counts as
  outside unless every simple command is a known local program with no option that runs another program;
  git counts as local only while the git config it reads names no program and includes no file, and
  diff, log and show also need `--no-ext-diff`. Once a session read outside content, every later
  rejection in it counts as outside.
- Session text reaches the distill and eval models inside randomly named tags, as data; the agent's own
  text (what it did, the call the user rejected) only inside the "observed agent behaviour" tags.
- Secrets, e-mail addresses, card and phone numbers are masked before an event is written.
- The commands that grant trust (`approve`, `approve-rule`, `reject`, `disable-rule`, `trust`, `rm` of a
  lesson with a rule, and eval's spending question inside an agent session) read the typed id from
  `/dev/tty`, never stdin, and refuse when an agent variable is set.
- The guard fails closed: a broken rule file, cache or integrity record, a guard error, an input too long
  to check, or a shell command intern cannot parse while it names intern or its files, all ask. In Codex,
  where a hook cannot ask, they deny.
- Built-in protection, always on: file tools may not write intern's store, a project's `.intern/`, Claude
  Code's transcripts, settings and plugin folder, Codex's sessions, `hooks.json` and `config.toml`, or the
  installed intern package and command. Shell commands are denied when they write to those paths
  (redirection, `tee`, `cp`, `mv`, `rm`, `sed -i` and similar with a protected target, or inline
  interpreter code that names them), run a trust command, or run intern with a changed environment
  (`env -i`/`-u`, `unset`, `INTERN_*=`, `PATH=`), under `script`, `expect` or `unbuffer`, or from inline
  code that uses `pty`.

## What `intern doctor` asks for

Claude Code permission deny rules (`Edit(...)`, which also cover Write, MultiEdit and NotebookEdit) for the
files that carry trust: `~/.intern/rules/**`, `integrity.json`, `trusted_projects.json`, `rules.cache`,
`tools.cache`, and `~/.claude/projects/**`, `~/.claude/settings*.json`, `~/.claude/plugins/**`. With the
sandbox on, the same intern paths in `sandbox.filesystem.denyWrite`; a path an `Edit` deny rule covers
counts, because Claude Code adds those to the sandbox itself. Not all of `~/.intern`: intern's own
`add`, `capture` and `promote` run in the sandboxed shell and must still write lessons and events.

## Known open attacks

This list is meant to be complete. If you find one that is not here, please open an issue.

1. **Pseudo-terminal self-approval.** An agent that removes the agent variables from its environment and
   starts `intern approve` under a pseudo-terminal it controls can read the question and type the id. The
   guard denies the obvious forms (`script`, `expect`, `unbuffer`, `env -i`/`-u`, inline `pty`,
   `os.forkpty`); a written script file that does the same is not caught. Accepted risk: the Claude Code
   permission rules and sandbox are what stop it.
2. **Obfuscated shell.** The guard reads commands as text. `int"ern" approve`, `$(printf intern)`,
   `cd .intern && rm lessons/x`, `${HOME}/.int''ern`, a variable holding the path, or a script file written
   first and run second, are not recognized. Unparseable commands that name intern ask, but split names do
   not name it.
3. **Consistent tampering.** An agent allowed to write both `integrity.json` and a rule file can change
   them so that they agree. The integrity record only catches edits that forget the record. Deny the
   files with `intern doctor`'s rules.
4. **Approved lesson edited later.** The text of a lesson that is already trusted can be rewritten in its
   file; recall uses the new text. Untrusted status cannot be removed this way, but content can change.
   The Edit deny rules stop the file tools; the built-in guard stops the obvious shell writes.
5. **Transcript forging.** An agent that can write `~/.claude/projects/<cwd>/<session>.jsonl` can forge a
   "human" message that verifies a correction. doctor asks to deny that folder.
6. **Codex.** Nothing ties a Codex hook to its rollout file, so Codex corrections are never verified
   (fail-safe: they need approval). Hosted tools such as web search run no PreToolUse hook, so the guard
   never sees them, and the rollout format is not a stable interface. Codex sets `CODEX_SANDBOX` only in
   sandboxed commands, so with the sandbox off an agent session may not be recognized by
   `agentenv.in_agent`; the terminal question still has to be answered.
7. **Generic agents.** The caller passes `agent_action` and `outside`; an agent that controls its own
   hook can lie about them. Generic corrections are never verified either.
8. **Background processes.** A command the agent starts in the background (`&`, `nohup`, `setsid`,
   `run_in_background`) can change files after its turn ends. intern then distrusts file-change signals
   for the rest of the session; a background process started in a way it does not recognize (a script
   that forks) is not caught.
9. **Git and the system config.** The git check reads the repository's, the worktree's and the user's
   config, not `/etc/gitconfig` and not attribute files outside the repository.
10. **The LLM.** Distill and eval send masked session text to the configured model command. Masking is
   pattern based and misses secrets that look like ordinary words.

## Reporting

Open a GitHub issue for anything on this page; for something exploitable that is not listed, use a
private security advisory on the repository.

## Transcripts and memory notes

Claude Code keeps session transcripts and its memory notes in the same folder (`~/.claude/projects/<project>/`).
Permission deny rules win over allow rules, so a deny on the whole folder cannot leave `memory/` writable.
`intern doctor` therefore asks for `Edit(~/.claude/projects/**/*.jsonl)`: the transcripts, not the notes.
intern's own guard protects the whole folder except `<project>/memory/`, checked on the real path (links
followed), and follows `cd` inside one command; like every guard check it is a speed bump, not a boundary.
