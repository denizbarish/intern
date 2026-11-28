"""Claude Code: the canonical format is Claude Code's own, so input and output pass through unchanged.

What is Claude Code specific beyond the field names stays where it was and is used only on this path:
transcript.py reads ``~/.claude/projects/<cwd slug>/<session>.jsonl`` (the turn before a correction, the
human message that verifies it), implicit.py reads rejections, repeated failures and file edits from it
at Stop, and both trust a transcript only when ``CLAUDE_CODE_SESSION_ID`` (set by Claude Code in hook
processes) matches the hook's ``session_id``.
"""
from __future__ import annotations

from typing import Any, Dict

NAME = "claude-code"
READS_TRANSCRIPT = True


def normalize(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return data


def render(event: str, out: str) -> str:
    return out
