---
description: Show whether intern's lessons hold: exposures, violations, compliance and rule proposals
argument-hint: "[--since 30d]"
allowed-tools: Bash(intern report:*), Bash(python3 -m intern_agent report:*)
---

Run `intern report $ARGUMENTS` (if `intern` is not found, `python3 -m intern_agent report $ARGUMENTS`).

Then summarize for the user in at most 8 lines:

1. Totals: lessons by kind, exposures, violations and how many came after the lesson was shown, repeat
   rate, correction false positive rate.
2. The most broken lessons (id, title, count) and any with compliance under 50%.
3. Rule proposals waiting: for each, the rule in one line and the commands the user runs in their own
   terminal: `intern approve-rule <id>` or `intern reject <id>`. Never run them yourself.

Use only numbers the command printed. If it prints "no lessons", say so in one line.
