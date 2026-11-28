# Architecture

intern is one Python package, `intern_agent`, standard library only. The core does not know which agent
it serves (design decision K1); everything agent specific is in `intern_agent/adapters/`.

## Data flow

```
 agent hook (Claude Code, Codex, generic)
      |  stdin JSON
      v
 entry.py  --agent X -->  adapters/X.normalize()   (canonical input)
      |
      +-- pre-tool ----> guard.py  (built-in protection, state checks, rules.cache)
      |                     | ask/deny -----------------------------------------------+
      |                     v nothing                                                  |
      |                  toolcache.py fast exit, else hooks.pre_tool -> retrieve.py    |
      |                                                                                |
      +-- user-prompt -> hooks.user_prompt: detect.py -> capture.py -> events.jsonl    |
      |                   implicit.refresh/changed_files (Claude Code transcripts)     |
      |                   retrieve.py -> lessons as additionalContext                  |
      |                                                                                |
      +-- stop --------> hooks.stop: implicit.scan (rejections, failures, edits)       |
      |                   distill.pending? -> spawn `intern distill` in background     |
      v                                                                                |
 adapters/X.render()  <-------------------------------------------------------------- +
      |  stdout JSON in the agent's format
      v
 agent

 intern distill (background or by hand)
   events.jsonl --> distill.py --(prompt with fenced, untrusted data)--> llm.py (claude -p, no tools)
        |                                  reply JSON (validated, never trusted)
        v
   lessons/*.md  +  stats.jsonl (decisions, violations)  +  rules/*.md (proposals)

 intern approve | approve-rule | trust  (a person on /dev/tty)
   agentenv.person_confirms --> lesson/rule/trust change --> integrity.record --> integrity.json
```

## Modules

| Layer | Modules | Role |
|---|---|---|
| Entry | `entry.py`, `__main__.py`, `cli.py` | The light hook path first, the full CLI only when needed |
| Adapters | `adapters/claude_code.py`, `codex.py`, `generic.py` | Agent hook input to canonical input, canonical output to the agent's |
| Hooks | `hooks.py` | What each hook event does with canonical input |
| Capture | `detect.py`, `capture.py`, `implicit.py`, `review.py`, `migrate.py` | Signals to events |
| Agent sessions | `transcript.py` (Claude Code), `adapters/codex.py` (Codex rollouts) | What the agent did; whether it read outside content |
| Learning | `distill.py`, `llm.py`, `prompts/distill.md` | Events to lessons, with the LLM |
| Recall | `retrieve.py`, `textsim.py`, `toolcache.py` | Scope, BM25 and time weight; the budget |
| Rules | `rules.py`, `guard.py`, `lifecycle.py` | Proposals, the ReDoS checks, the PreToolUse guard, retirement |
| Measuring | `counters.py`, `report.py`, `evaluate.py`, `prompts/eval_*.md` | Exposures, violations, compliance, blind replay |
| Trust | `agentenv.py`, `trust.py`, `integrity.py`, `doctor.py` | Who is at the keyboard; what a person approved; settings check |
| Storage | `store.py`, `lesson.py`, `frontmatter.py`, `events.py`, `fsutil.py`, `lock.py`, `config.py`, `toml_lite.py`, `redact.py` | Files, atomic writes, masking, settings |
| Export | `export.py` | The managed block for AGENTS.md, CLAUDE.md and Cursor rules |

## Canonical hook input and output

Input uses Claude Code's field names, the first adapter: `session_id`, `cwd`, `prompt`, `tool_name`,
`tool_input`, `transcript_path`, plus `agent_action`, `outside`, `tool` and `paths` when an adapter knows
what the agent just did. Output is `""` or Claude Code's `hookSpecificOutput` JSON. An adapter whose
agent cannot "ask" turns ask into deny. A failure before the guard has decided, in a non-Claude adapter,
denies the call.

## Budgets

The PreToolUse hook runs before every tool call. It imports only what the guard needs, answers most calls
from `tools.cache` without loading the lesson parser, and the git config check reads small files with an
mtime cache. Stop reads at most 2 MB of new transcript; recall at most 3 lessons and 600 tokens.

## State

Everything is a file under `~/.intern` (see the README's table): append-only JSONL logs for events and
counts, markdown for lessons and rules, small JSON files for caches and the integrity record. Writes are
atomic (temp file and rename) and commands that change state take a lock.
