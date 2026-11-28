---
description: Review intern's lessons and rules with the intern curator subagent and get the commands only you should run
argument-hint: "[what to focus on, e.g. rules, duplicates, this week]"
---

Use the `intern:intern` subagent to review intern's state. Pass it this focus from the user, if any:
$ARGUMENTS

When it returns, show the user its report as it is. Do not run any `intern approve`, `approve-rule`,
`trust`, `reject`, `disable-rule` or `rm` command it lists: those are for the user's own terminal.
