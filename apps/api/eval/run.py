"""RAG evaluation harness.

Indexes a target repo with the *currently configured* providers, runs a frozen
question set through the real retrieval + chat path, and reports:

  Recall@k · Hit@k · MRR · Citation precision   (deterministic, LLM-free)
  Faithfulness                                  (optional, LLM-judged)

Run from apps/api:

  # deterministic retrieval metrics only
  PYTHONPATH=. EMBEDDING_PROVIDER=gemini GEMINI_API_KEY=... python -m eval.run

  # add the LLM-judged faithfulness pass
  PYTHONPATH=. LLM_PROVIDER=gemini EMBEDDING_PROVIDER=gemini GEMINI_API_KEY=... \
      python -m eval.run --faithfulness

Results are written to eval/results.md. The numbers are only as good as the
embedding model — mock embeddings exist to prove the harness runs, not to
report quality. Always label the provider (the harness does this for you).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import tempfile
import time

from git import Repo

from app.indexing import parser as ts_parser
from app.providers.base import ChatMessage
from app.providers.registry import get_embedding_provider, get_llm_provider
from app.services.chat_service import _SYSTEM_PROMPT, _format_context
from app.services.indexing_service import _collect_files
from app.services.vectorstore import get_vector_store
from eval import metrics

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_questions(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)


def _index(repo_full_name: str, embedder, store) -> tuple[str, int, int]:
    """Clone + chunk + embed the repo into a scratch collection. Returns
    (collection_id, files, chunks)."""
    collection_id = "eval_" + repo_full_name.replace("/", "_")
    workdir = tempfile.mkdtemp(prefix="osae-eval-")
    try:
        Repo.clone_from(f"https://github.com/{repo_full_name}.git", workdir, depth=1)
        rel_files, sources, _ = _collect_files(workdir)
        chunks = []
        for rel, text in sources.items():
            chunks.extend(ts_parser.chunk_file(rel, text))

        store.ensure_collection(collection_id, embedder.dim)
        batch = 64
        for i in range(0, len(chunks), batch):
            window = chunks[i : i + batch]
            vectors = embedder.embed([c.text for c in window])
            payloads = [
                {
                    "path": c.path,
                    "start_line": c.start_line,
                    "end_line": c.end_line,
                    "kind": c.kind,
                    "name": c.name,
                    "text": c.text,
                }
                for c in window
            ]
            store.upsert(collection_id, vectors, payloads)
        return collection_id, len(rel_files), len(chunks)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


_JUDGE_PROMPT = (
    "You are a strict evaluator. Given a QUESTION, the CONTEXT that was "
    "retrieved, and an ANSWER, decide whether every factual claim in the ANSWER "
    "is supported by the CONTEXT. Reply with ONLY a JSON object: "
    '{"faithful": true|false, "reason": "<short>"}.'
)


def _judge_faithfulness(llm, question: str, context: str, answer: str) -> bool | None:
    if llm.name.startswith("mock"):
        return None  # the mock can't judge; report N/A rather than a fake score
    raw = llm.complete(
        [
            ChatMessage(role="system", content=_JUDGE_PROMPT),
            ChatMessage(
                role="user",
                content=f"QUESTION:\n{question}\n\nCONTEXT:\n{context}\n\nANSWER:\n{answer}",
            ),
        ]
    )
    try:
        start, end = raw.index("{"), raw.rindex("}") + 1
        return bool(json.loads(raw[start:end]).get("faithful"))
    except (ValueError, json.JSONDecodeError):
        return None


def run(repo: str | None, k: int, faithfulness: bool) -> None:
    data = _load_questions(os.path.join(HERE, "questions.json"))
    repo = repo or data["repo"]
    questions = data["questions"]

    embedder = get_embedding_provider()
    llm = get_llm_provider()
    store = get_vector_store()

    print(f"Indexing {repo} with embeddings={embedder.name} ...")
    t_index = time.perf_counter()
    collection_id, n_files, n_chunks = _index(repo, embedder, store)
    index_secs = time.perf_counter() - t_index
    print(f"  {n_files} files, {n_chunks} chunks in {index_secs:.1f}s\n")

    recalls, hits, rrs, precisions, faithfuls = [], [], [], [], []
    retrieval_ms: list[float] = []
    rows = []
    for q in questions:
        relevant = set(q["relevant"])
        # Wall-clock for one query's retrieval: embed the question + vector
        # search. Meaningful only with real providers/vector-store (labeled).
        t_q = time.perf_counter()
        query_vec = embedder.embed([q["question"]])[0]
        hits_ = store.search(collection_id, query_vec, limit=k)
        retrieval_ms.append((time.perf_counter() - t_q) * 1000)
        ranked = metrics.dedupe_preserve_order([h.path for h in hits_])

        r = metrics.recall_at_k(ranked, relevant, k)
        h = metrics.hit_at_k(ranked, relevant, k)
        rr = metrics.reciprocal_rank(ranked, relevant)
        p = metrics.citation_precision_at_k(ranked, relevant, k)
        recalls.append(r); hits.append(h); rrs.append(rr); precisions.append(p)

        f_mark = "—"
        if faithfulness:
            context = _format_context(hits_)
            answer = llm.complete(
                [
                    ChatMessage(role="system", content=_SYSTEM_PROMPT),
                    ChatMessage(role="system", content=context),
                    ChatMessage(role="user", content=q["question"]),
                ]
            )
            verdict = _judge_faithfulness(llm, q["question"], context, answer)
            if verdict is not None:
                faithfuls.append(1.0 if verdict else 0.0)
                f_mark = "yes" if verdict else "NO"

        rows.append((q["id"], round(r, 2), int(h), round(rr, 2), round(p, 2), f_mark))
        print(f"  {q['id']:<18} recall@{k}={r:.2f} hit={int(h)} rr={rr:.2f} prec={p:.2f} faithful={f_mark}")

    store.delete_repo(collection_id)

    summary = {
        f"Recall@{k}": metrics.mean(recalls),
        f"Hit@{k}": metrics.mean(hits),
        "MRR": metrics.mean(rrs),
        f"Citation precision@{k}": metrics.mean(precisions),
    }
    if faithfuls:
        summary["Faithfulness"] = metrics.mean(faithfuls)

    perf = {
        "index_secs": round(index_secs, 1),
        "median_retrieval_ms": round(statistics.median(retrieval_ms), 1),
        "p95_retrieval_ms": round(sorted(retrieval_ms)[int(len(retrieval_ms) * 0.95) - 1], 1),
    }

    print("\n=== Aggregate ===")
    for metric, value in summary.items():
        print(f"  {metric:<24} {value:.3f}")
    print(f"  {'index time':<24} {perf['index_secs']}s")
    print(f"  {'median retrieval':<24} {perf['median_retrieval_ms']} ms")

    _write_report(repo, k, embedder.name, llm.name if faithfulness else None,
                  n_files, n_chunks, len(questions), summary, perf)
    print(f"\nWrote {os.path.join(HERE, 'results.md')}")


def _write_report(repo, k, emb_name, llm_name, n_files, n_chunks, n_q, summary, perf) -> None:
    lines = [
        "# Retrieval evaluation results",
        "",
        f"- **Repo:** `{repo}` ({n_files} files, {n_chunks} chunks)",
        f"- **Question set:** {n_q} frozen, hand-labeled questions (`eval/questions.json`)",
        f"- **Embeddings:** `{emb_name}`",
        f"- **Judge (faithfulness):** `{llm_name or 'not run'}`",
        f"- **k:** {k}",
        f"- **Generated:** {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}",
        "",
        "| Metric | Score |",
        "| --- | --- |",
    ]
    for metric, value in summary.items():
        lines.append(f"| {metric} | {value:.3f} |")
    lines.append(f"| Index time | {perf['index_secs']}s |")
    lines.append(f"| Median retrieval latency | {perf['median_retrieval_ms']} ms |")
    lines.append(f"| p95 retrieval latency | {perf['p95_retrieval_ms']} ms |")
    lines.append("")
    lines.append("_Reproduce: `PYTHONPATH=. python -m eval.run` (see `eval/run.py`)._")
    with open(os.path.join(HERE, "results.md"), "w") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="RAG retrieval eval harness")
    ap.add_argument("--repo", default=None, help="owner/name (default: from questions.json)")
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--faithfulness", action="store_true", help="run the LLM-judged pass")
    args = ap.parse_args()
    run(args.repo, args.k, args.faithfulness)


if __name__ == "__main__":
    main()
