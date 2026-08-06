# City Concierge v2 — Rebuild Plan

> **Humans start at [`START-HERE.md`](START-HERE.md)** — what you personally do, in order.
>
> **For agentic workers:** Execute one phase per session. Each phase file is self-contained:
> read `README.md` + `PROGRESS.md` + the phase file, then execute. Steps use checkbox
> (`- [ ]`) syntax for tracking. Follow `00-WORKFLOW.md` for session/review discipline.

**Goal:** Rebuild City Concierge as a fast, simple RAG pipeline — off GCP (out of credits),
onto free-tier infra — keeping the data and the proven modules, deleting the agent loop,
LangGraph, provider adapters, and MLflow runtime coupling.

**Architecture:** Replace the plan→act→critique tool-loop agent (3–8 sequential LLM calls/request)
with a deterministic pipeline: **parse → retrieve (parallel, no LLM) → compose → validate/repair
(deterministic) → retime**, streaming over SSE. Two LLM calls per request typical. The DB moves
from Cloud SQL to a self-hosted Postgres 18 + pgvector on Oracle Cloud Always Free, via
pg_dump/pg_restore (schema is portable pgvector; ~5,800 places, tens of MB).

**Tech Stack:** FastAPI + psycopg2 + pgvector, OpenAI SDK directly (structured outputs —
**no LangChain/LangGraph in v2**), Vite + React frontend. Everything runs on one Oracle
Ampere A1 Always Free instance (4 OCPU / 24 GB / 100 GB disk): Postgres in Docker, the API
in Docker, Caddy terminating TLS and serving the built frontend from the same origin.
Nightly backups to OCI Object Storage. No Neon, no Render, no Vercel, no GCP.

**Why one box** (decided 2026-08-05): the source is Postgres 18 and `pg_restore` cannot
restore into an older major version, which rules out managed targets stuck on 17; and every
free managed tier in the earlier plan came with a cold start (Render 30-60s, Neon ~500ms)
that would show up in exactly the demo this project exists for.

## Why rebuild (evidence from the v1 review, 2026-07-15)

- Latency is architectural: gpt-4o-mini decides one tool call per round, strictly
  sequential, revision loops up to `max_steps=8`. The critique "judge" is already
  deterministic (`checks.py`) — the LLM isn't judging, it's *driving*, slowly.
- The tool-loop is why every reasoning model breaks (`_prune_for_llm` drops reasoning
  state; `adapters/` exists to fight this and still loses). Single-shot structured
  calls make the whole problem vanish.
- MLflow is load-bearing at runtime for no reason: `/chat` 503s if the registry is
  unreachable, and model config *only* comes from MLflow run params. v2 uses env/YAML config.
- The eval harness re-implements prod message-threading (~180 lines) and has diverged
  twice. v2 evals test pipeline stages as functions + a small HTTP e2e set.
- Data layer is the easy part: no Cloud-SQL-specific code in the app path, no PG18-only
  SQL, standard `vector(1536)` + HNSW.

## Phases

| # | Phase | File | Depends on | Rough effort |
|---|-------|------|-----------|--------------|
| 1 | Data rescue (pg_dump from Cloud SQL) | `01-data-rescue.md` | — | 1–2 h · **URGENT: only copy, backups are off** |
| 2 | Oracle box + DB migration + backups | `02-oracle-box-and-db.md` | 1 | half day |
| 3 | New repo scaffold + module port | `03-new-repo-scaffold.md` | 2 | half day |
| 4 | Pipeline backend (the core rewrite) | `04-pipeline-backend.md` | 3 | 2–3 days |
| 5 | Evals | `05-evals.md` | 4 | 1 day |
| 6 | Frontend rebuild (streaming) | `06-frontend.md` | 4 | 1–2 days |
| 7 | Deploy + CI + Terraform | `07-deploy.md` | 4 (6 for frontend) | 1 day |

Phases 5 and 6 can run in parallel after 4. Track status in `PROGRESS.md`.

**Start the Oracle signup during phase 01, not phase 02.** A1 capacity is a lottery and
"Out of host capacity" can take days of retries; an idle instance costs nothing and holds
your slot. The home region cannot be changed after signup.

## Global constraints

- Python 3.10+, ruff (line-length 100, rules E,F,I,N,UP,B,SIM), pytest with `asyncio_mode = "auto"`.
- **No LangChain/LangGraph, no MLflow, no `sys.path` hacks** in v2. Provider SDKs directly.
- Model config from env/`configs/model.yaml` only. Default anchor: `openai/gpt-5.4-mini`
  (cheap + fast, chosen by measurement in phase 04), but v2's architecture must work with
  any structured-output-capable model.
- All secrets via `.env` (gitignored); `.env.example` documents every var.
- The composer may only emit `place_id`s that appear in the candidate lists it was given —
  enforced server-side by validation, not by prompt hope.
- Every phase ends with its Verification section passing before the PR opens.
- v1 repo (`mlops_city_concierge`) is read-only reference material — never modify it during
  the rebuild, at all. This plan lives in the v2 repo from day one (see `START-HERE.md`).

## What we keep from v1 (the port list)

| v1 file | v2 destination | Why |
|---|---|---|
| `scripts/db/init.sql` + alembic DDL (subset) | fresh baseline migration | schema (slimmed, see 03) |
| `app/tools/retrieval.py` (SQL bodies) | `app/pipeline/retrieve.py` | proven pgvector + geo queries |
| `app/tools/filters.py` | `app/pipeline/filters.py` | structured filter → SQL, 442 loc of edge cases |
| `app/agent/critique/checks.py` | `app/pipeline/validate.py` | 9 deterministic checks = runtime guard **and** eval scorer |
| `app/agent/swap.py` (candidate-substitution core only) | `app/pipeline/repair.py` | deterministic repair |
| `app/tools/directions.py`, `app/tools/booking.py` | `app/services/` | Google Directions + booking URLs |
| `app/retriever.py` (`build_embedding`) | `app/pipeline/embed.py` | embedding call + cache |
| `scripts/ingest_places_sf.py`, `scripts/embed_places_pgvector_v2.py` | `scripts/` | data refresh path |
| `app/agent/prompts.py`, slot-intake prompt in `main.py` | raw material for `app/prompts.py` | rewrite, don't copy |
| `frontend/src/api/chat.js`, `state/*.js`, `MapView.jsx` pattern | `frontend/` | contract + reducers + Maps wiring |

**Explicitly left behind:** `app/agent/graph.py`, `adapters/`, `revision.py`, `viability.py`,
`gemini_compat`, `llm_factory.py`, eval prod-threading machinery, `eval_matrix.py` subprocess
fan-out, MLflow scripts, loop-falsifier machinery, `.planning/`, the 38k-line test suite
(port intent, not code), v1's GCP Terraform (v2 gets a fresh ~100-line OCI config in phase
07), GCP CI workflows, `city_chunks` + v1 `place_embeddings` tables, mp4s.
