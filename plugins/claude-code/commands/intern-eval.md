---
description: Replay a lesson's past mistakes with and without it; a blind judge scores whether the agent repeated them (paid model calls)
argument-hint: "<lesson-id> [--cases N] [--budget-usd X]"
allowed-tools: Bash(intern eval:*), Bash(python3 -m intern_agent eval:*)
---

1. Run `intern eval $ARGUMENTS --dry-run` (if `intern` is not found, `python3 -m intern_agent eval $ARGUMENTS --dry-run`).
   It prints how many cases and model calls the run would make and calls nothing.
2. Tell the user the numbers in one line and that every case is three paid model calls, capped by the
   budget. Run the real eval only when the user asked for it in this conversation:
   `intern eval $ARGUMENTS --yes`.
3. Summarize in at most 5 lines, using only numbers the command printed: repeat rate without and with the
   lesson, the difference and its interval, the cost, and the warning when there were fewer than 10 cases
   (then the result is a hint, not proof). Say that these are repair cases (the same situations again).

If it prints `no evidence event to replay`, say the lesson has nothing to replay yet.
