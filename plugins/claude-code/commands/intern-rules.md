---
description: List intern's proposed and active rules and how to approve, reject or turn them off
argument-hint: "[--all]"
allowed-tools: Bash(intern rules:*), Bash(python3 -m intern_agent rules:*), Bash(intern guard:*)
---

Run `intern rules $ARGUMENTS` (if `intern` is not found, `python3 -m intern_agent rules $ARGUMENTS`).

Show each rule in one line: id, status, what it does, its lesson and how often it fired (`hits`).

For a `proposed` rule, give the user the commands to run in their own terminal:

```
intern approve-rule <id>
intern reject <id>
```

For an `active` rule: `intern disable-rule <id>` turns it off, and `intern guard --test <id> '<command>'`
shows whether a command would be asked about or denied. You may run `intern guard --test` to answer a
question about a rule. Never run `approve-rule`, `reject` or `disable-rule` yourself: the guard denies them, they ask a person to
type the id on the terminal, and a rule only counts when a person chose it. Do not edit files under
`~/.intern` either; if intern says its state changed outside intern, tell the user to run `intern doctor`.
