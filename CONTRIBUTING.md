# Contributing

Thanks for helping. A few rules keep intern small and safe.

- **Standard library only**, Python 3.9 and newer. No new dependency without an issue first.
- **Tests:** `python3 -m unittest discover -s tests`. Tests never touch the real `~/.intern`, `~/.claude`
  or `~/.codex` (see `tests/helpers.py`), never call a real model (`tests/fake_llm.py`), and use synthetic
  transcripts and rollouts, never copies of real sessions.
- **Anything that touches trust** (capture, provenance, the guard, approval, integrity, export) comes with
  a test that tries to get around it, and fails closed when unsure. Add new known limits to
  `docs/security.md` instead of leaving them implicit.
- **Hooks stay light:** the PreToolUse path runs before every tool call. Import lazily and measure.
- **A new agent** is a new module in `intern_agent/adapters/` with `normalize` and `render`; the core does
  not learn agent names. Verify the agent's hook format from its official docs and write down what you
  could not verify.
- **Style:** English in code, docs and messages; plain words; no long dashes. Keep functions small and
  modules single-purpose; follow the file you are in.
- **Changes** go in `CHANGELOG.md` under the next version.
