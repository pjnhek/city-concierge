# City Concierge v2

A same-day itinerary builder for San Francisco: ask for an evening out, get a
timed, walkable plan grounded in ~5,800 real places.

v2 replaces v1's plan-act-critique agent loop (3-8 sequential LLM calls per
request) with a deterministic pipeline:

```
parse -> retrieve (parallel, no LLM) -> compose -> validate/repair (deterministic) -> retime
```

Two LLM calls per request, streamed over SSE. No LangChain, no LangGraph, no
MLflow at runtime. Everything runs on a single Oracle Ampere A1 instance:
Postgres 18 + pgvector in Docker, the API in Docker, Caddy terminating TLS and
serving the built frontend from the same origin.

The rebuild is planned and tracked in [`rebuild_plan/`](rebuild_plan/) —
start at [`rebuild_plan/START-HERE.md`](rebuild_plan/START-HERE.md), and see
[`rebuild_plan/PROGRESS.md`](rebuild_plan/PROGRESS.md) for current status.

## Layout

| Path | What lives there |
|---|---|
| `app/pipeline/` | the stages: embed, filters, retrieve, validate, repair |
| `app/services/` | outbound integrations: Google Directions, booking URLs |
| `alembic/` | one baseline migration for the slimmed schema |
| `configs/model.yaml` | provider/model config (replaces v1's MLflow registry) |
| `scripts/` | data refresh path: ingest places, embed places |
| `tests/unit`, `tests/e2e` | unit tests run anywhere; e2e needs a live DB |

## Development

```bash
uv sync
make check       # lint + typecheck + test + the no-legacy-deps guard
make dev         # uvicorn on :8000
```

Copy `.env.example` to `.env` and fill it in. `DATABASE_URL` points at the
Oracle Postgres, reached over an SSH tunnel in development.
