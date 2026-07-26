"""Deterministic retrieval-quality metrics.

All functions operate on a *ranked, de-duplicated list of file paths* the
retriever returned for a query, and a set of ground-truth relevant file paths.
No LLM is involved, so these numbers are exact and reproducible — the
foundation of an honest eval. (Faithfulness, which does need an LLM judge,
lives in run.py and is reported separately.)
"""
from __future__ import annotations


def dedupe_preserve_order(paths: list[str]) -> list[str]:
    """First-occurrence-wins de-dupe: chunk hits collapse to a file ranking."""
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _matches(path: str, relevant: set[str]) -> bool:
    # Ground truth is stored as path suffixes (e.g. "click/parser.py") so labels
    # are robust to the repo's src/ prefix.
    return any(path == r or path.endswith(r) for r in relevant)


def recall_at_k(ranked_files: list[str], relevant: set[str], k: int) -> float:
    """Fraction of the relevant files that appear in the top-k results."""
    if not relevant:
        return 0.0
    topk = ranked_files[:k]
    hit = sum(1 for r in relevant if any(_matches(p, {r}) for p in topk))
    return hit / len(relevant)


def hit_at_k(ranked_files: list[str], relevant: set[str], k: int) -> float:
    """1.0 if at least one relevant file is in the top-k, else 0.0."""
    return 1.0 if any(_matches(p, relevant) for p in ranked_files[:k]) else 0.0


def reciprocal_rank(ranked_files: list[str], relevant: set[str]) -> float:
    """1 / rank of the first relevant file (0 if none retrieved)."""
    for i, p in enumerate(ranked_files, start=1):
        if _matches(p, relevant):
            return 1.0 / i
    return 0.0


def citation_precision_at_k(ranked_files: list[str], relevant: set[str], k: int) -> float:
    """Of the top-k files the retriever surfaced, the fraction that are relevant."""
    topk = ranked_files[:k]
    if not topk:
        return 0.0
    correct = sum(1 for p in topk if _matches(p, relevant))
    return correct / len(topk)


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0
