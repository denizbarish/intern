---
description: Save a lesson you give in your own words, so intern recalls it when it applies
argument-hint: <the lesson, e.g. "read the exit code before git push, never pipe tests into grep">
allowed-tools: Bash(intern add:*), Bash(python3 -m intern_agent add:*)
---

The user wants this saved as a lesson:

$ARGUMENTS

1. Read the note and, if this conversation shows the mistake it refers to, use that for context. Do not
   invent details the note and the conversation do not support.
2. Turn it into these fields (write in the user's language, one short sentence each):
   - title: the rule as an instruction, at most 90 characters
   - `--did`: what went wrong, if known
   - `--instead`: what to do (required)
   - `--why`: the reason, if known
   - `--do` / `--dont`: a short good and bad example (a command or a line of code), if one fits
   - `--tool`: tool names it is about, such as `Bash` or `Bash:git push`; `--path`: file globs; `--intent`:
     tags such as deploy, git, migration, ui, test, security, docs. Leave out what does not apply.
   - `--project` only if the user says the lesson is for this repository alone.
3. Run it, quoting every value in single quotes (write a single quote inside a value as `'\''`):

   ```sh
   intern add '<title>' --instead '<instead>' --did '<did>' --why '<why>' --tool Bash --intent git --json
   ```

   If `intern` is not found, run the same arguments with `python3 -m intern_agent add`. If that fails too,
   tell the user to install it with `pip install intern-agent` and stop.
4. Verify: the command prints `{"id": "L-...", ...}`. Run `intern show <id>` and check that the title and
   "Instead" read as the user meant. If a field is wrong, add a corrected lesson and ask the user to run `intern rm <id>` in their terminal.
5. Reply in two lines: the lesson id and its title, then: "Saved as untrusted because I wrote it; run
   `intern approve <id>` in your terminal to keep it." Never run `intern approve` yourself.
