"""Spot a correction in a user message.

This only proposes a *candidate*: the patterns are cheap and run on every prompt, so they over-match on
purpose, and the distill step (an LLM) decides whether the message really corrected the agent. Text in
code blocks, inline code and quoted lines (``> ...``) is ignored: a pasted log saying "that's wrong" is
not the user saying it.
"""
from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import dataclass, field
from typing import Iterable, List, Tuple

THRESHOLD = 1.0  # a strong pattern alone, or two weak ones
MAX_TEXT = 20000  # a correction is said in the first lines; pasted logs after that are not read

# (name, pattern, weight). Patterns run on folded text (see _fold), so Turkish letters with and without
# their marks both match: "hâlâ", "hala" and "HÂLÂ" are the same word here.
PATTERNS = {
    "en": [
        ("no-comma", r"^\s*no\s*[,.!]", 1.0),
        ("thats-wrong", r"\b(?:that'?s|that is|this is|it'?s)\s+(?:wrong|not right|incorrect)\b", 1.0),
        ("not-like-that", r"\bnot like (?:that|this)\b", 1.0),
        ("again-question", r"\bagain\s*\?", 1.0),
        ("told-you", r"\bi (?:already )?(?:told|asked) you\b", 1.0),
        ("dont-do", r"\bdon'?t do (?:that|this|it)\b", 1.0),
        ("dont", r"\b(?:don'?t|do not|never)\s+(?:use|do|run|add|change|touch|write)\b", 0.5),
        ("why-did-you", r"\bwhy (?:did|would) you\b", 1.0),
        ("revert", r"\b(?:revert|undo|roll back)\b", 0.5),
        ("still-broken", r"\bstill (?:broken|failing|wrong|not working|doesn'?t work|fails)\b", 1.0),
        ("wrong", r"\bwrong\b", 0.5),
    ],
    "tr": [
        ("yine-olmadi", r"\byine (?:olmad[ıi]|olmuyor|ayn[ıi]|yanl[ıi][şs]|bozuk|hata)", 1.0),
        ("yine", r"\byine\b", 0.5),
        ("hala-olmuyor", r"\bh[âa]l[âa] (?:olmuyor|olmad[ıi]|[çc]al[ıi][şs]m[ıi]yor|bozuk|ayn[ıi])", 1.0),
        ("boyle-olmamali", r"\bb[öo]yle (?:olmamal[ıi]|olmaz|de[ğg]il)\b", 1.0),
        ("soylemistim", r"\b(?:bunu |sana |zaten )?s[öo]ylemi[şs]tim\b", 1.0),
        # "neden ... yaptın": a second person singular past verb (-dın/-din/-dun/-dün/-tın/...), not a noun
        # that happens to end the same way (altın, kadın, bütün, yakın).
        ("neden-yaptin", r"\bneden\b[^.?!\n]{0,60}?\b(?!(?:alt|kad|yak|ak|sat|ayd)[ıi]n\b|b[üu]t[üu]n\b"
                         r"|t[üu]t[üu]n\b)\w+[dt][ıiuü]n\b", 1.0),
        ("yanlis", r"\byanl[ıi][şs]\b(?! anlamad[ıi]ysam)", 1.0),
        ("hayir", r"^\s*hay[ıi]r\s*[,.!]|\bhay[ıi]r,?\s+(?:[öo]yle|b[öo]yle|o)\s+de[ğg]il\b", 1.0),
        # A negative imperative from a short list of verbs an agent gets told off for; "silme işlemi" (the
        # delete action) and similar nouns are left out.
        ("yapma", r"\b(?:yapma|etme|koyma|silme|de[ğg]i[şs]tirme|dokunma)\b"
                  r"(?!\s+(?:i[şs]lem|buton|d[üu][ğg]me|[öo]zelli|s[üu]re))", 1.0),
        ("calismiyor", r"\b[çc]al[ıi][şs]m[ıi]yor\b", 1.0),
        ("ise-yaramadi", r"\bi[şs]e yaramad[ıi]\b", 1.0),
        ("bozdun", r"\bboz(?:dun|mu[şs]sun)\b", 1.0),
        ("oyle-demedim", r"\b[öo]yle (?:demedim|s[öo]ylemedim|istemedim)\b", 1.0),
        ("geri-al", r"\bgeri al\b", 1.0),
        ("olmamis", r"\bolmam[ıi][şs]\b", 1.0),
        ("dikkat-et", r"\bdikkat et\b", 0.5),
        ("kac-kere", r"\bka[çc] (?:kere|kez|defa)\b", 1.0),
    ],
}

# Short replies that approve rather than correct. A message made only of these is never a candidate.
POSITIVE = {
    "en": {"yes", "yep", "yeah", "ok", "okay", "thanks", "thank", "you", "great", "good", "nice", "perfect",
           "sure", "go", "ahead", "lgtm", "cool", "done", "fine", "right", "correct", "exactly"},
    "tr": {"evet", "tamam", "tamamdir", "olur", "tesekkurler", "tesekkur", "ederim", "sagol", "super",
           "harika", "guzel", "iyi", "peki", "devam", "et", "aynen", "dogru", "eyvallah", "oldu", "mukemmel"},
}

_FENCE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", re.S)
_INLINE = re.compile(r"`[^`\n]*`")
_QUOTE = re.compile(r"^\s*>.*$", re.M)
_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i", "â": "a", "Â": "a", "î": "i", "û": "u"})
_ASCII = str.maketrans("şğüöçŞĞÜÖÇ", "sguocsguoc")


@dataclass
class Detection:
    score: float = 0.0
    matched: List[str] = field(default_factory=list)

    @property
    def candidate(self) -> bool:
        return self.score >= THRESHOLD


def _fold(text: str) -> str:
    # Keep Turkish marks other than the dotless i, so patterns can match "ş" and "s" with [şs]; ı and I are
    # folded to i first because str.lower() turns "I" into "i" and "İ" into "i" plus a combining dot.
    return text.translate(_FOLD).lower().replace("’", "'")


def strip_quoted(text: str) -> str:
    return _QUOTE.sub(" ", _INLINE.sub(" ", _FENCE.sub(" ", text)))


@lru_cache(maxsize=8)
def _compiled(languages: Tuple[str, ...]) -> List[Tuple[str, "re.Pattern[str]", float]]:
    out = []
    for language in languages:
        for name, pattern, weight in PATTERNS.get(language, []):
            # Patterns are written with Turkish letters; folded text has no "ı", so allow "i" there too.
            out.append((f"{language}:{name}", re.compile(pattern.replace("ı", "i"), re.I | re.M), weight))
    return out


def _only_positive(folded: str, languages: Iterable[str]) -> bool:
    words = re.findall(r"[a-z']+", folded.translate(_ASCII))
    allowed = set().union(*(POSITIVE.get(language, set()) for language in languages))
    return 0 < len(words) <= 4 and all(word.strip("'") in allowed for word in words)


def detect(text: str, languages: Iterable[str] = ("en", "tr")) -> Detection:
    languages = list(languages)
    if not text or not text.strip():
        return Detection()
    folded = _fold(strip_quoted(text[:MAX_TEXT]))
    if _only_positive(folded, languages):
        return Detection()
    result = Detection()
    for name, pattern, weight in _compiled(tuple(languages)):
        if pattern.search(folded):
            result.matched.append(name)
            result.score += weight
    result.score = round(result.score, 2)
    return result
