# 03 — Repo scaffold + module port

**Goal:** The `city_concierge_v2` repo (created in step 0, currently holding only
`rebuild_plan/`) now installs, lints, connects to the Oracle Postgres, and contains the
ported v1 modules compiling under the new layout — **no pipeline logic yet** (that's phase 04).

**Prereqs:** Phase 02 (Oracle box + DB live). The repo already exists from step 0.

## Running this phase before phase 02 (added 2026-08-05)

Phase 02 is blocked on Oracle A1 "Out of host capacity", which is outside our control and
may clear in minutes or days. Most of this phase does not actually need a live database, so
it can run first. Split it:

| Task | Needs a live DB? | Run now? |
|---|---|---|
| 1. Scaffold tree, `pyproject.toml`, ruff, `.env.example` | no | **yes** |
| 2. Port `config.py` + `db.py` + `resolve_database_url` unit test | no | **yes** |
| 3. Baseline alembic migration + `one_time_db_cleanup.sql` + `stamp head` | **yes** | defer |
| 4. Port modules (embed, filters, retrieve, validate, services) + unit tests | no | **yes** |
| 5. `app/main.py` `/health` hitting `SELECT 1` | **yes** for the smoke test | write it, defer the test |
| 6. Update `PROGRESS.md`, push, open PR | no | **yes**, scoped to what landed |

**Write task 3's migration and task 5's endpoint anyway** — just don't claim their
verification passed. Mark them explicitly unverified in the PR and in `PROGRESS.md`, and
finish them in a short phase 03b once the box is up. Do not stub, mock, or fake a database
connection to make a verification step go green; an honest "deferred" beats a green check
that proves nothing.

The Verification block below is the **full-phase** gate. When running split, run only the
first three commands (ruff, mypy, pytest, and the langchain/mlflow grep) and say so.

## Target tree

```
city_concierge_v2/
  app/
    __init__.py
    main.py               # FastAPI app; /health only in this phase
    config.py             # pydantic-settings; env-driven; NO MLflow fields
    db.py                 # psycopg2 pool: get_conn() ctx manager (v1 app/db.py + app/db_pool.py, merged)
    geo.py                # haversine + arrival-time chaining (from v1 app/agent/planning.py)
    pipeline/
      __init__.py
      models.py           # Stop/UserConstraints/Itinerary (from v1 app/agent/state.py, minus the graph)
      embed.py            # build_embedding + lru cache  (from v1 app/retriever.py)
      filters.py          # from v1 app/tools/filters.py
      retrieve.py         # SQL bodies from v1 app/tools/retrieval.py, as plain functions
      validate.py         # from v1 app/agent/critique/checks.py (drop refinement_minimal_edit's eval-only coupling if it doesn't port cleanly)
      repair.py           # (phase 04; stub module now)
    services/
      directions.py       # from v1 app/tools/directions.py
      booking.py          # from v1 app/tools/booking.py
    prompts.py            # (phase 04)
  alembic/                # fresh single baseline migration (schema below)
  alembic.ini
  configs/
    model.yaml            # provider/model/temperature — replaces MLflow registry
  scripts/
    ingest_places.py      # from v1 scripts/ingest_places_sf.py
    embed_places.py       # from v1 scripts/embed_places_pgvector_v2.py (target table: place_embeddings)
    one_time_db_cleanup.sql
  tests/
    conftest.py           # autouse fixture clearing the process-wide lru_caches
    unit/
    e2e/
  frontend/               # (phase 06; empty dir + .gitkeep)
  pyproject.toml
  .env.example
  Makefile
  rebuild_plan/           # already here from step 0; the only copy
```

## Slimmed schema (the fresh alembic baseline)

Keep only: `places_raw`, `place_embeddings` (v1's `place_embeddings_v2`, renamed),
`place_documents` view (pointing at the renamed table), functions `place_is_open`,
`neighborhood_of`, `price_level_rank`, and `user_query_log`.
**Drop:** `city_chunks`, v1 `place_embeddings`, `place_query_hits`,
`places_ingest_query_checkpoints` (re-add only if the ingest script port truly needs it —
prefer simplifying the script), `places_ingest_query_proposals`, `place_relations`.

Migration mechanics against the already-populated Oracle DB: write the baseline migration
to match the *slimmed* schema, then run a one-time cleanup SQL on the box
(`ALTER TABLE place_embeddings_v2 RENAME TO place_embeddings;` recreate the view against
it; `DROP TABLE` the dropped list; `DROP TABLE alembic_version;`) and `alembic stamp head`.
Keep that cleanup script in `scripts/one_time_db_cleanup.sql` for auditability.

## Dependencies (pyproject, keep it this small)

- main: `fastapi`, `uvicorn[standard]`, `psycopg2-binary`, `pydantic`, `pydantic-settings`,
  `openai` (embeddings + chat + structured outputs), `httpx` (Directions), `alembic`,
  `pyyaml`, `python-dotenv`
- dev: `pytest`, `pytest-asyncio`, `ruff`, `mypy`
- **Not present:** langchain*, langgraph, mlflow, google-cloud-*. If a ported module
  imports langchain, rewrite the import away during the port — that's part of this phase.

## Tasks

- [x] **1.** Scaffold the tree above into the existing repo, `pyproject.toml`
  (poetry or uv — pick uv for v2; faster and simpler), ruff config copied from v1
  values, `.env.example` with: `DATABASE_URL`, `OPENAI_API_KEY`,
  `GOOGLE_PLACES_API_KEY`, `GOOGLE_DIRECTIONS_API_KEY`, `LLM_PROVIDER`, `LLM_MODEL`. Commit.
- [x] **2.** Port `config.py` + `db.py` (strip MLflow/Cloud-SQL fields; `DATABASE_URL` only,
  plus optional `POSTGRES_*` fallback if trivial). Unit test: `resolve_database_url`
  precedence. Commit.
- [x] **3.** Write the baseline alembic migration for the slimmed schema; write
  `scripts/one_time_db_cleanup.sql`; run cleanup + `alembic stamp head` against the box;
  verify with `alembic current` and the phase-02 sanity SQL (adjusted for renamed table). Commit.
  **Run and verified 2026-08-05** against a local `pgvector/pgvector:pg18` restore of the same
  phase-01 dump (the Oracle box is still blocked; the database is real, not a mock). Cleanup ran
  clean, `alembic current` reports `a1f4c9d20e11 (head)`, all sanity checks hold. Running it
  found one defect: five `NOT NULL` constraints kept their `place_embeddings_v2_*` names, so the
  two schema paths did not converge. Fixed in the same script.
- [x] **4.** Port modules per the tree, one commit per module, with their most valuable v1
  unit tests rewritten to the new import paths (target: the *behavioral* tests for
  filters/checks, not the mock-heavy graph tests). Dispatch Sonnet subagents for the bulk
  port; orchestrator reviews each diff for leftover langchain/mlflow imports.
- [x] **5.** `app/main.py` with `/health` hitting `SELECT 1` on the box. e2e smoke test. Commit.
  **Verified 2026-08-05.** `DATABASE_URL=... uv run pytest tests/e2e -v` -> `2 passed` (was 2
  skipped), and `uvicorn` + `curl -s localhost:8001/health` -> `{"status":"ok","db":"ok"}` (HTTP
  200). Still unmocked; it skips loudly wherever no database is configured.
- [x] **6.** Update `PROGRESS.md`, push, open PR #1 (scoped to what landed).

## Verification

```bash
uv run ruff check . && uv run mypy app/
uv run pytest tests/ -v                  # all green
grep -rE "langchain|langgraph|mlflow" app/ scripts/ pyproject.toml   # NO matches
uv run uvicorn app.main:app --port 8001 &
curl -s localhost:8001/health            # {"status":"ok","db":"ok"}
```

**Exit criteria:** all four pass; PR open.

**Split-run status (2026-08-05):** the first three commands passed — ruff clean, mypy clean on
15 source files, `248 passed, 2 skipped` (the 2 skips were the `/health` e2e pair), grep returns
no matches. The fourth needed a live Postgres and was deferred to 03b.

## 03b — the deferred half ✅ DONE 2026-08-05

Ran against a **local Postgres**, not the Oracle box: phase 02 is still blocked on A1 capacity,
but that blocks the *box*, not Postgres. Same image (`pgvector/pgvector:pg18`), same phase-01
dump, same commands. This is a real database with the real 5,855-place corpus — nothing here is
mocked or stubbed.

```bash
docker run -d --name cc-pg -e POSTGRES_USER=cc -e POSTGRES_PASSWORD=localdev \
  -e POSTGRES_DB=city_concierge -p 127.0.0.1:5435:5432 \
  -v cc-pgdata:/var/lib/postgresql pgvector/pgvector:pg18
```

1. ✅ `one_time_db_cleanup.sql` ran clean; every sanity check in its trailing block holds
   (5855 / 5855 / 5855 / 0; `price_level_rank` = 2; the three dropped tables are NULL).
2. ✅ `make stamp-head` then `uv run alembic current` -> `a1f4c9d20e11 (head)`.
3. ✅ `DATABASE_URL=... uv run pytest tests/e2e -v` -> **2 passed** (was 2 skipped).
4. ✅ `uvicorn` + `curl -s localhost:8001/health` -> `{"status":"ok","db":"ok"}`, HTTP 200.
5. ✅ Tasks 3 and 5 flipped above; `PROGRESS.md` updated.
6. ✅ **Convergence proof (never previously attempted).** Fresh `alembic upgrade head` into a
   scratch database, then `pg_dump --schema-only` diffed against the cleaned restored one. They
   did **not** converge; see the decisions log. Fixed, re-run from a clean restore, and the
   diff is now empty apart from comment text inside `place_is_open` (executable source is
   md5-identical — the check is in the cleanup script's trailing block).

Two corrections to the commands this phase and phase 02 documented, both found by running them:

- The PG18 image **rejects** a volume mounted at `/var/lib/postgresql/data` and exits 1. Mount
  `/var/lib/postgresql` instead. Phase 02's `docker-compose` must use the new path.
- `pg_restore` has **no** `--exclude-table` flag (only `pg_dump` does). Exclude `place_relations`
  with a TOC list: `pg_restore -l` -> `grep -v place_relations` -> `pg_restore -L`.

## Starter prompt

> Read `rebuild_plan/README.md`, `PROGRESS.md`, and `rebuild_plan/03-new-repo-scaffold.md`
> (in the v1 repo at `../mlops_city_concierge/` if not yet copied here). Execute phase 03.
> The v1 repo is read-only reference. Use Sonnet subagents for bulk porting; you review
> every ported module for langchain/mlflow leftovers. TDD where the phase file says so;
> one commit per module.
