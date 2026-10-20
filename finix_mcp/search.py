"""BM25 ranking over index chunks. No external dependencies.

Why BM25 and not embeddings: the corpus is ~300 pages, developer questions are full of
exact identifiers (``merchant_identity``, ``Finix-Version``, ``TRxxxx``), and a lexical
ranker gets those right without an API key, a vector store, or a model download. It also
keeps the server fully offline, which matters for a stdio tool that Claude Desktop starts
on every launch.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from .indexer import Chunk, DocsIndex

TOKEN_RE = re.compile(r"[a-z0-9]+(?:[_\-][a-z0-9]+)*")
STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from",
    "how", "i", "if", "in", "is", "it", "my", "of", "on", "or", "that", "the", "this",
    "to", "what", "when", "where", "which", "with", "you", "your", "we", "our", "will",
}

K1 = 1.4
B = 0.75
TITLE_WEIGHT = 2.5     # title/heading tokens count extra
LEGACY_PENALTY = 0.7   # deprecated API example pages rank below live guides


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in TOKEN_RE.findall(text.lower()):
        if tok in STOPWORDS:
            continue
        out.append(tok)
        # Also emit the pieces of snake_case / kebab-case identifiers so
        # "merchant identity" matches "merchant_identity" and vice versa.
        if "_" in tok or "-" in tok:
            out.extend(p for p in re.split(r"[_\-]", tok) if p and p not in STOPWORDS)
    return out


@dataclass
class Hit:
    chunk: Chunk
    score: float


class BM25Index:
    def __init__(self, index: DocsIndex):
        self.index = index
        self.chunks = index.chunks
        self.doc_tf: list[Counter] = []
        self.doc_len: list[int] = []
        self.df: Counter = Counter()
        self.postings: dict[str, list[int]] = defaultdict(list)

        for i, ch in enumerate(self.chunks):
            tokens = tokenize(ch.text)
            title_tokens = tokenize(f"{ch.page.title} {ch.heading}")
            tf = Counter(tokens)
            for t in title_tokens:
                tf[t] += TITLE_WEIGHT
            self.doc_tf.append(tf)
            self.doc_len.append(len(tokens) + len(title_tokens))
            for t in tf:
                self.df[t] += 1
                self.postings[t].append(i)

        self.n = len(self.chunks)
        self.avgdl = (sum(self.doc_len) / self.n) if self.n else 1.0

    def idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))

    def search(self, query: str, limit: int = 5, source: str | None = None) -> list[Hit]:
        q_terms = tokenize(query)
        if not q_terms:
            return []
        scores: dict[int, float] = defaultdict(float)
        for term in set(q_terms):
            idf = self.idf(term)
            for i in self.postings.get(term, ()):
                tf = self.doc_tf[i][term]
                denom = tf + K1 * (1 - B + B * self.doc_len[i] / self.avgdl)
                scores[i] += idf * (tf * (K1 + 1)) / denom

        hits: list[Hit] = []
        for i, s in scores.items():
            ch = self.chunks[i]
            if source and ch.page.source != source:
                continue
            if ch.page.legacy:
                s *= LEGACY_PENALTY
            hits.append(Hit(chunk=ch, score=s))
        hits.sort(key=lambda h: h.score, reverse=True)

        # One chunk per page in the top results keeps the list diverse; a second chunk
        # from the same page only appears once every other page has had its turn.
        seen_pages: set[str] = set()
        primary, overflow = [], []
        for h in hits:
            (overflow if h.chunk.page.path in seen_pages else primary).append(h)
            seen_pages.add(h.chunk.page.path)
        return (primary + overflow)[:limit]


def excerpt(text: str, query: str, width: int = 420) -> str:
    """Return the window of ``text`` densest in query terms, trimmed to ``width`` chars."""
    terms = set(tokenize(query))
    if len(text) <= width:
        return text
    best_start, best_score = 0, -1
    step = max(40, width // 4)
    for start in range(0, max(1, len(text) - width), step):
        window = text[start:start + width].lower()
        score = sum(window.count(t) for t in terms)
        if score > best_score:
            best_start, best_score = start, score
    snippet = text[best_start:best_start + width].strip()
    prefix = "…" if best_start > 0 else ""
    suffix = "…" if best_start + width < len(text) else ""
    return f"{prefix}{snippet}{suffix}"
