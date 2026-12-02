# RepoScout

**Live:** [open-source-ai-engineer.vercel.app](https://open-source-ai-engineer.vercel.app)

An agentic platform for understanding and contributing to GitHub repositories:
index any repo, ask questions and get answers **cited to exact files and
lines**, then let an agent draft a pull request for an issue, **gated by a
confidence score and explicit human approval**.

---

## What it does

- **Structure-aware indexing.** Shallow clone, then **Tree-sitter** parses
  Python, TypeScript and TSX at function/class boundaries (exported
  declarations, interfaces, types and enums included), with a line-window
  fallback. Every chunk keeps its file path and line range. Test and example
  folders are skipped and each repo is capped at 900 chunks, source before docs.
- **Persistent vector search.** Chunks are embedded and stored in **Qdrant**
  (Qdrant Cloud in production), so indexes survive restarts and redeploys.
  Point ids are deterministic, so re-indexing overwrites instead of duplicating.
- **Repository chat (RAG).** Answers are grounded in retrieved code and return
  `file:start-end` citations.
- **Architecture map.** Core modules, layers, entry points and language mix.
- **Contribution agent.** Syncs a repo's open issues, analyses each one
  (complexity, suitability, strategy), and drafts a fix as unified diffs:
  - **Confidence gate:** a score from complexity, file count and category.
    Below 50% the agent returns *guidance* instead of a draft.
  - **Human approval gates:** a draft must be **approved** in review, then
    published with an explicit **confirm**, and even then it opens a **draft**
    PR. Each gate is enforced server-side.
- **Bring-your-own provider.** Gemini (free tier), OpenAI, Ollama or an
  offline mock, chosen per user; keys are encrypted at rest. New users start on
  the server's configured provider.

### Running on free tiers

| Limit | How RepoScout handles it |
|---|---|
| Gemini embeddings: 30k tokens/min, 100 items/min, **1,000 items/day** | Token- and item-aware batching, a rolling one-minute budget, `retryDelay`-aware retries, network-error retries, a clear fail-fast message on the daily cap, and skipping tests/examples (e.g. `pallets/click`: 1,206 → 448 chunks) |
| Gemini chat models get retired (404) or overloaded (503/429) | `GEMINI_CHAT_MODEL=auto` lists the key's models, probes them, prefers Flash-Lite, and falls back across models |
| Qdrant Cloud suspends idle free clusters, then deletes them | `/health` does a real round-trip to Postgres and Qdrant; `.github/workflows/keep-alive.yml` calls it every two days |
| Render free Postgres expires | Production uses Neon (does not expire) |

## Architecture

```
apps/
  api/            FastAPI backend (Python)
    app/
      providers/  LLM + embedding abstraction (gemini | openai | ollama | mock)
      indexing/   cloner, Tree-sitter parser/chunker, architecture mapper
      services/   indexing pipeline, RAG chat, vector store
      api/routes/ health, repositories, chat
      models/     SQLAlchemy models
  web/            Next.js 14 + TypeScript + Tailwind dashboard
infra/            docker-compose (Postgres + Redis + Qdrant)
docs/             PRD, TRD, AI Agent design, GitHub App design, UX spec, roadmap
```

## Quick start

### Option A — zero dependencies (fastest)

Runs on SQLite + in-memory vectors + offline mock AI. Great for a first look.

```bash
# 1. Backend
cd apps/api
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
DATABASE_URL="sqlite:///./dev.db" QDRANT_URL="http://localhost:59999" \
  PYTHONPATH=. uvicorn app.main:app --port 8000
# (unreachable QDRANT_URL -> automatic in-memory vector store)

# 2. Frontend (new terminal)
cd apps/web
npm install
cp .env.local.example .env.local
npm run dev            # http://localhost:3000
```

Open http://localhost:3000 and index e.g. `pallets/click`.

### Option B — full local stack (Docker)

```bash
make infra-up          # Postgres + Redis + Qdrant
make api-install && make api-dev
make web-install && make web-dev
```

### Connect a real AI provider (optional)

Copy `apps/api/.env.example` to `apps/api/.env` and set, for example:

```env
LLM_PROVIDER=openai
EMBEDDING_PROVIDER=openai
OPENAI_API_KEY=sk-...
```

or point `LLM_PROVIDER=ollama` at a local Ollama instance. With a real provider
the chat returns fully synthesized answers instead of the extractive mock.

## Deployment

Frontend on Vercel, API + worker + Postgres + Redis on Render, vectors on Qdrant
Cloud — all GitHub-connected, so **every push to `main` auto-deploys**. Step-by-step
guide: **[DEPLOYMENT.md](DEPLOYMENT.md)**.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/SuhaniChatterjee/Open-Source-AI-Engineer)

The app **refuses to boot** with `ENVIRONMENT=production` if any insecure default
is still in place (dev-login enabled, default session secret, missing encryption
key, SQLite, localhost CORS…). It exits and logs exactly what to fix rather than
silently serving an open door.

## Background jobs

Indexing, contribution drafting, and publishing run off the request path. Two
modes, chosen by `TASK_BACKEND`:

- **`inline`** (default) — FastAPI BackgroundTasks. Zero-config, non-blocking,
  great for dev. No Redis needed.
- **`celery`** — enqueue to a Redis-backed Celery worker for real horizontal
  scaling. Set `TASK_BACKEND=celery`, run Redis, and start a worker:

```bash
make worker    # celery -A app.worker.celery_app worker (TASK_BACKEND=celery)
```

Or with Docker: `docker compose -f infra/docker-compose.yml --profile worker up`.
Enqueued tasks fall back to running inline if no worker is up
(`CELERY_TASK_ALWAYS_EAGER`), so work is never silently dropped.

## Database migrations

The schema is managed by **Alembic**. The API runs `alembic upgrade head` on
startup, so a fresh database is created (and an existing one upgraded)
automatically — no manual step for normal dev. SQLite uses batch mode so column
changes work there too.

```bash
make migrate                 # apply migrations (alembic upgrade head)
make migration m="add x"     # autogenerate a migration after changing models
make migrate-down            # roll back one revision
make db-stamp                # mark a pre-Alembic DB as up-to-date (one-time)
```

A test (`tests/test_migrations.py`) fails if the models and migrations drift
apart, so a new column can't be shipped without its migration.

## Evaluation

Retrieval quality is measured, not assumed. A reproducible harness
(`apps/api/eval/`) runs a **frozen, hand-labeled question set** for
`pallets/click` — 12 questions, each mapped to the ground-truth source files
that answer it — through the real index → retrieve → chat path and reports:

| Metric | What it measures |
| --- | --- |
| **Recall@k** | fraction of relevant files retrieved in the top-k |
| **Hit@k** | share of questions with ≥1 relevant file retrieved |
| **MRR** | mean reciprocal rank of the first relevant file |
| **Citation precision@k** | of the files cited, the fraction that are relevant |
| **Faithfulness** | (LLM-judged) answers make only context-supported claims |

The retrieval metrics are fully deterministic (no LLM), so results are exact
and reproducible. Each run also reports **index time** and **median / p95
retrieval latency** for the configured providers. Run it:

```bash
cd apps/api
# reports are labeled with the embedding provider used
PYTHONPATH=. EMBEDDING_PROVIDER=gemini GEMINI_API_KEY=... python -m eval.run
PYTHONPATH=. LLM_PROVIDER=gemini EMBEDDING_PROVIDER=gemini GEMINI_API_KEY=... \
    python -m eval.run --faithfulness   # adds the faithfulness pass
```

**Baseline (k=8, 165 files / ~1.1k chunks):**

| Embeddings | Recall@8 | Hit@8 | MRR | Citation precision@8 |
| --- | --- | --- | --- | --- |
| `mock` (hash bag-of-words — floor) | 0.33 | 0.42 | 0.18 | 0.07 |
| `gemini` / `openai` (semantic) | _run to populate_ | | | |

The `mock` row is a deliberate no-semantics floor: it validates that the
harness discriminates (a real embedder should score far higher) and shows that
weak answers come from weak *retrieval*, not just generation. Production runs
use a real embedding model — regenerate the table with the command above.

## Testing

```bash
cd apps/api && source .venv/bin/activate && PYTHONPATH=. pytest -q
```

**105 tests** cover Tree-sitter chunking (Python/TS/TSX names and line
ranges), the indexing pipeline, vector store persistence, Gemini request
shaping, model selection and quota handling, the contribution agent's
confidence and approval gates, the GitHub writer, issue intelligence, startup
security checks, `/health`, and a migration-drift test that fails if models
and Alembic migrations diverge. CI runs them on every push and pull request,
plus the frontend's TypeScript check and production build.

## API surface (core)

| Method | Path | Purpose |
|--------|------|---------|
| GET  | `/api/v1/health` | Liveness + active providers |
| GET  | `/api/v1/repositories` | List indexed repos |
| POST | `/api/v1/repositories` | Add + index a repo (`{"repo": "owner/name"}`) |
| GET  | `/api/v1/repositories/{id}` | Repo detail |
| GET  | `/api/v1/repositories/{id}/status` | Latest index-job progress |
| GET  | `/api/v1/repositories/{id}/architecture` | Architecture map |
| POST | `/api/v1/repositories/{id}/chat` | Ask a question (returns answer + citations) |
| DELETE | `/api/v1/repositories/{id}` | Remove repo + vectors |

Interactive docs at `http://localhost:8000/docs`.

## Roadmap

Built: repository intelligence, cited chat, architecture map, issue
intelligence, and confidence-gated PR drafting with human approval.
Next, see [`docs/Development-Roadmap.md`](docs/Development-Roadmap.md):
discovery across repositories, and an autonomous mode that still only
produces drafts. Human approval before any write to GitHub stays mandatory.

## Documentation

See [`docs/README.md`](docs/README.md) for the full PRD, TRD, AI Agent design,
GitHub App design, UX specification, and development roadmap.
