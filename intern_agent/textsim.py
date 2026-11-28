"""Text similarity without dependencies: a tokenizer for English and Turkish, and Okapi BM25.

Tokens are folded to plain ASCII letters (``şema`` and ``sema`` are one word, as are ``İ``, ``I`` and
``ı``), stop words are dropped, and each token is cut to its first five letters. The cut is a crude but
well studied stemmer for Turkish, where suffixes pile up (``migration'ı``, ``deploy'dan``), and it is
harmless enough for English (``deploy`` and ``deployment`` meet at ``deplo``).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Dict, List, Sequence

STEM = 5
_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u",
                       "Ü": "u", "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "â": "a", "Â": "a", "î": "i",
                       "û": "u"})
_WORD = re.compile(r"[a-z0-9]+")
STOP = frozenset("""
a an the and or but if then else of to in on at by for with from as is are was were be been it its this
that these those there here i you we they he she me my your our do does did not no so can will would
should could just also than into out up about what which who how why when where all any some more most
ve veya ile ama ya da de da ki bu su o bir icin gibi daha cok en mi mu mi ne neden nasil ben sen biz
siz onlar var yok olarak olan diye kadar sonra once her hic
""".split())


def tokens(text: str) -> List[str]:
    folded = text.translate(_FOLD).lower()
    return [word[:STEM] for word in _WORD.findall(folded) if word not in STOP and len(word) > 1]


class BM25:
    """Okapi BM25 over a fixed list of documents (k1 1.5, b 0.75, the usual defaults)."""

    def __init__(self, documents: Sequence[str], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.docs = [Counter(tokens(doc)) for doc in documents]
        self.lengths = [sum(doc.values()) for doc in self.docs]
        self.average = (sum(self.lengths) / len(self.docs)) if self.docs else 0.0
        frequency: Counter = Counter()
        for doc in self.docs:
            frequency.update(doc.keys())
        count = len(self.docs)
        self.idf: Dict[str, float] = {term: math.log(1 + (count - seen + 0.5) / (seen + 0.5))
                                      for term, seen in frequency.items()}

    def scores(self, query: str) -> List[float]:
        terms = set(tokens(query))
        out = []
        for doc, length in zip(self.docs, self.lengths):
            total = 0.0
            norm = self.k1 * (1 - self.b + self.b * length / self.average) if self.average else self.k1
            for term in terms:
                hits = doc.get(term)
                if hits:
                    total += self.idf[term] * hits * (self.k1 + 1) / (hits + norm)
            out.append(total)
        return out
