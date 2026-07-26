"""Tests for the retrieval-eval metrics — these numbers must be exact."""
from __future__ import annotations

import json
import os

from eval import metrics


def test_dedupe_preserves_first_occurrence_order():
    assert metrics.dedupe_preserve_order(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


def test_recall_at_k_partial_and_full():
    ranked = ["src/click/parser.py", "src/click/utils.py", "src/click/core.py"]
    relevant = {"click/parser.py", "click/core.py"}
    assert metrics.recall_at_k(ranked, relevant, k=3) == 1.0
    assert metrics.recall_at_k(ranked, relevant, k=1) == 0.5  # only parser in top-1
    assert metrics.recall_at_k(ranked, {"click/missing.py"}, k=3) == 0.0


def test_hit_at_k():
    ranked = ["a/x.py", "src/click/core.py"]
    assert metrics.hit_at_k(ranked, {"click/core.py"}, k=2) == 1.0
    assert metrics.hit_at_k(ranked, {"click/core.py"}, k=1) == 0.0


def test_reciprocal_rank():
    ranked = ["a.py", "b.py", "src/click/types.py"]
    assert metrics.reciprocal_rank(ranked, {"click/types.py"}) == 1 / 3
    assert metrics.reciprocal_rank(ranked, {"click/nope.py"}) == 0.0


def test_citation_precision():
    ranked = ["src/click/core.py", "docs/x.md", "tests/y.py", "src/click/parser.py"]
    relevant = {"click/core.py", "click/parser.py"}
    # 2 of 4 top-k files are relevant
    assert metrics.citation_precision_at_k(ranked, relevant, k=4) == 0.5
    # top-1 is relevant
    assert metrics.citation_precision_at_k(ranked, relevant, k=1) == 1.0


def test_suffix_matching_survives_src_prefix():
    # ground truth "click/core.py" must match "src/click/core.py"
    assert metrics.hit_at_k(["src/click/core.py"], {"click/core.py"}, k=1) == 1.0
    # but must NOT match an unrelated file that merely contains the string
    assert metrics.hit_at_k(["src/click/core_helpers.py"], {"click/core.py"}, k=1) == 0.0


def test_frozen_question_set_is_wellformed():
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "eval", "questions.json")
    data = json.load(open(path))
    assert data["repo"] == "pallets/click"
    qs = data["questions"]
    assert len(qs) >= 10
    ids = [q["id"] for q in qs]
    assert len(ids) == len(set(ids)), "question ids must be unique"
    for q in qs:
        assert q["question"].strip()
        assert q["relevant"], f"{q['id']} has no ground-truth labels"
        assert all(r.startswith("click/") for r in q["relevant"])
