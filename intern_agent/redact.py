"""Mask secrets and personal data before anything is written to disk.

Events and lessons are plain files that users read, copy and paste into issues. Whatever was in the
conversation (an API key, a phone number) must not survive into them. Masking errs on the safe side, but
not so far that ordinary prose ("the token expired") or code (``token = get_token()``) is destroyed.

Every pattern has bounded repetition, so the cost stays linear in the input: hooks pass large tool output
through here, and a quadratic pattern would stall the session.
"""
from __future__ import annotations

import re
from typing import Callable, List, Tuple

MASK = "[redacted]"

_SECRET_WORDS = r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret)"


def _keep(group: int) -> Callable[[re.Match], str]:
    """Replace the match but keep the first ``group`` groups (a key name, a URL prefix)."""
    return lambda m: "".join(m.group(i) for i in range(1, group + 1)) + MASK


_RULES: List[Tuple[re.Pattern, Callable[[re.Match], str]]] = [
    (re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.{0,10000}?-----END [A-Z ]{0,40}PRIVATE KEY-----", re.S),
     lambda m: MASK),
    # scheme://user:password@host keeps scheme and user
    (re.compile(r"\b([a-z][a-z0-9+.-]{1,20}://[^\s:/@]{1,64}:)[^\s@/]{1,128}(@)", re.I),
     lambda m: m.group(1) + MASK + m.group(2)),
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|pk|rk)-[A-Za-z0-9_-]{16,200}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,100}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{30,120}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,60}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,60}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,200}"), lambda m: MASK),
    (re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}(?![A-Z0-9])"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"), lambda m: MASK),
    (re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,2000}\.[A-Za-z0-9_-]{8,2000}\.[A-Za-z0-9_-]{8,2000}"),
     lambda m: MASK),
    # Bearer credentials, with or without an Authorization header in front.
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/-]{8,2000}=*"), _keep(1)),
    # KEY=value, key: value, "key": "value". The key may be part of a longer name (DB_PASSWORD,
    # aws_secret_access_key). A value that is a call (get_token()) is code, not a secret.
    (re.compile(r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_-]{0,40}?" + _SECRET_WORDS + r"[A-Za-z0-9_-]{0,30}[\"']?)"
                r"(\s{0,3}[:=]\s{0,3})"
                r"(?![A-Za-z_$][\w$.]{0,80}\()"
                r"(\"[^\"\n]{1,500}\"|'[^'\n]{1,500}'|[^\s,;)\]}]{1,500})"), _keep(2)),
    (re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}(?![A-Za-z])"),
     lambda m: MASK),
]
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_PHONE = re.compile(r"(?<![\w.])\(?\+?\d[\d ()-]{8,20}\d(?![\w.])")
_DATE_START = re.compile(r"\(?\d{4}-\d{2}-\d{2}")


def _luhn(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _card(match: re.Match) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return MASK if 13 <= len(digits) <= 19 and _luhn(digits) else match.group(0)


def _phone(match: re.Match) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    # A phone looks like one: +country code, a trunk 0 (05321234567), or grouped digits. A bare run of
    # digits (a Unix timestamp, an order id) and a date or date-time are not phones.
    if _DATE_START.match(raw):
        return raw
    body = raw.lstrip("(")
    if body.startswith("+") and 10 <= len(digits) <= 15:
        return MASK
    if body.startswith("0") and len(digits) in (10, 11):
        return MASK
    if re.search(r"[ ()-]", raw) and 10 <= len(digits) <= 13:
        return MASK
    return raw


def redact(text: str) -> str:
    if not text:
        return text
    for pattern, replace in _RULES:
        text = pattern.sub(replace, text)
    text = _CARD.sub(_card, text)
    return _PHONE.sub(_phone, text)
