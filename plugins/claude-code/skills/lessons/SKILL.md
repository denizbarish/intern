---
name: lessons
description: Record your own friction as a papercut with `intern capture --gate papercut` when a tool, flag, doc, skill or instruction does not work as expected (a rejected flag, a command that fails but exits 0, conflicting instructions, the same error three rounds in a row, a step that depends on one machine). Record code review and security review findings with `intern capture --gate review-finding` or `intern import-review`, and suggestions you leave for later with `intern capture --gate deferred`. Also use it when intern lessons appear in your context, when an intern rule asks about or blocks a tool call, when intern proposes a rule, and when the user asks to save something "as a rule" or "as a lesson".
---

# intern

intern keeps lessons from past mistakes and shows the ones that apply. Its hooks already capture the
user's corrections and recall lessons on their own; this skill covers what only you can do.

## 1. A lesson appears in your context

Hook context that starts with `Past lessons from your user's corrections` lists lessons as
`- [L-id] title` with `Instead`, `Do` and `Don't` lines.

1. Before acting, check whether each lesson applies to what you are about to do. It applies when its
   title or `Instead` line concerns the files, tool or kind of work in front of you.
2. If it applies, follow `Instead` and `Do`, and avoid `Don't`. The user's current instruction wins over a
   lesson; when they conflict, follow the user and say which lesson you set aside.
3. If a lesson is plainly wrong or outdated, keep working and tell the user its id so they can remove it
   (`intern rm <id>`). Do not delete lessons yourself.

Verify: your next action matches the lesson's `Instead`, or your reply names the lesson you set aside.

## 2. Record a papercut

Record one when something meant to help you did not work as it says: a flag the tool rejects though its
help lists it, a command that fails but exits 0, a query that should match and returns nothing, a skill
step that does not hold, two instructions that conflict, the same error three rounds in a row, a step
that only works on one machine. Record the friction, not the user's correction (the hooks catch those).

1. Fix or work around the problem first, so you know what worked.
2. Pick `kind`: `broken-flag`, `wrong-doc`, `silent-error`, `instruction-conflict`, `missing-step`,
   `env-dependency`, `flaky`, `slow-or-costly` or `other`.
3. Set `outside` to `true` if, in this task, you read web pages, mail, issue or pull request text, or other
   content from outside the user and their machine. Lessons from such turns are never recalled.
4. Run, with one JSON object on stdin:

   ```sh
   intern capture --gate papercut <<'JSON'
   {"target": "gh pr create", "kind": "broken-flag",
    "tried": "gh pr create --fill-first", "expected": "a PR titled from the first commit",
    "happened": "unknown flag --fill-first on gh 2.40", "fix": "use --fill and edit the title",
    "workaround": "", "tool": "Bash", "paths": [], "outside": false}
   JSON
   ```

   `target`, `kind` and `happened` are required. With `fix` or `workaround` filled in, the papercut becomes
   a lesson at the next distill without an LLM call. You wrote it, so the lesson waits as untrusted until
   the user runs `intern approve <id>` in their own terminal; intern also reads this session's transcript
   itself to see whether the turn read outside content. Your `outside` value can only make a lesson less
   trusted, never more.
5. Verify: the command prints an event id (`E-...`). Do not mention it to the user unless asked.

## 3. Record review findings and deferred suggestions

**Review findings.** When a review (a code-reviewer or security agent, or a review you ran) reports
findings, record each one, so intern can count a kind of finding that keeps coming back.

1. If the review printed lines in the form `file:line | severity | finding | fix`, save them to a file and
   run `intern import-review <file> --reviewer <code-reviewer|security|...>`; `-` reads stdin.
2. Otherwise run, per finding:

   ```sh
   intern capture --gate review-finding <<'JSON'
   {"reviewer": "code-reviewer", "file": "src/users.ts", "line": 42, "severity": "high",
    "finding": "N+1 query inside the loop", "fix": "load the users in one query"}
   JSON
   ```

   `finding` is required. `severity` is `critical`, `high`, `medium`, `low` or `info`.
3. Record what the reviewer found, in its words. Do not record findings you made up, and do not record
   the same finding twice.

Verify: `import-review` prints `N findings`, or `capture` prints an event id (`E-...`). Findings you record
stay untrusted until the user approves the lesson.

**Deferred suggestions.** When you write a suggestion to a backlog instead of doing it (a "not done"
list in your report, a backlog note, a TODO the user asked you to leave), record it once:

```sh
intern capture --gate deferred <<'JSON'
{"item": "add pagination to /users", "reason": "out of scope for this task", "by": "code-reviewer"}
JSON
```

It never becomes a lesson; `intern report` counts the backlog and its age. Do not read or rewrite the
user's backlog files for this.

## 4. The user says "save this as a rule" or "remember this"

1. Write the lesson from what the user said and what went wrong: a title that is the rule, `--instead`,
   and `--did`, `--why`, `--do`, `--dont`, `--tool`, `--path`, `--intent` where they apply.
2. Run `intern add '<title>' --instead '<instead>' ... --json`, single-quoting every value.
3. Verify with `intern show <id>` that it reads as the user meant, then tell them the id. A lesson you add
   from this session is stored as untrusted: tell the user to run `intern approve <id>` in their own
   terminal to keep it.
4. If the user wants it enforced, propose a rule (section 5).

## 5. Rules: proposals, asks and blocks

A lesson broken again and again becomes a rule proposal. A rule is binding: an active `hook-check` rule
makes the PreToolUse hook ask the user or deny the call, with a reason that starts `intern rule R-...`.

- **A tool call is asked about or denied with `intern rule R-...`.** Do not retry the same call in another
  form to get past it. Read the message, change the approach to what the lesson says, or ask the user. If
  the rule looks wrong, tell the user its id; they can test it with `intern guard --test <id> '<command>'`
  and turn it off with `intern disable-rule <id>`.
- **A rule is proposed** (`intern distill` prints `proposed`, `intern rules` lists `proposed`, or the user
  asks to make a lesson binding). Show the user the rule in one line (`intern rules` gives it) and the two
  commands, and leave the decision to them:

  ```
  intern approve-rule R-xxxxxx    # turn it on
  intern reject R-xxxxxx          # turn it down; it is not proposed again
  ```

  Never run `approve-rule`, `reject`, `disable-rule`, `approve`, `trust` or `rm` yourself: the guard
  denies them, they ask a person to type the id on the terminal, and a rule only counts when a person
  chose it. Never edit or write files under `~/.intern`, `.intern/` or `~/.claude/projects`.
- **You propose one** when the user asks for enforcement: `intern promote <lesson-id> --tool Bash
  --pattern '<regex on the command>' [--unless '<regex>'] --decision ask --message '<one sentence>'`, or
  `--kind instruction --text '<one line>'` when no tool call can be checked. Keep the regex short; intern
  rejects patterns that backtrack badly. Then present it as above.

Verify: after a proposal, your reply names the rule id and both commands, and you ran neither.

## When something fails

| Symptom | Cause | Recovery |
|---|---|---|
| `intern: command not found` | The CLI is not on PATH | Run the same arguments with `python3 -m intern_agent`; if that fails, ask the user to `pip install intern-agent` |
| `intern: papercut needs ...` | A required field is empty | Fill `target`, `kind` and `happened` and run again |
| `intern: kind must be one of ...` | Unknown `kind` | Pick the closest kind from the list, or `other` |
| `intern: severity must be one of ...` | Unknown `severity` in a review finding | Use `critical`, `high`, `medium`, `low` or `info` |
| `import-review` prints `0 findings` | The report is not in `file:line \| severity \| finding \| fix` lines | Record each finding with `intern capture --gate review-finding` |
| `intern eval` exits 2 asking for `--yes` | Eval makes paid model calls | Show the user the `--dry-run` numbers; run it with `--yes` only when they asked for it |
| `intern: stdin is not JSON` | Quoting broke the JSON | Use the `<<'JSON'` heredoc exactly as above |
| `intern add` exits 2 with `--project needs a git repository` | Not inside a repository | Drop `--project`; the lesson goes to the global store |
| A recalled lesson is wrong | Bad distill or outdated | Tell the user the id; they decide on `intern rm` |
| `run this yourself in a separate terminal` (deny or exit 2) | You ran a command that grants trust, changes a rule or writes intern's files | Stop; give the user the exact command to run |
| `intern state changed outside intern; run intern doctor` (ask) | Rule, trust or integrity files were edited by hand | Tell the user to run `intern doctor`; do not edit the files |
| `intern promote` exits 2 with `backtracking` or `does not compile` | The regex is unsafe or broken | Write a simpler pattern without nested quantifiers |
