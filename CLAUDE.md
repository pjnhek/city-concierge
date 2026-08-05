# City Concierge v2

Global preferences in `~/.claude/CLAUDE.md` still apply. This file adds only what is
specific to this project.

## Orientation: read these first, in this order

1. `rebuild_plan/PROGRESS.md` is the **only** cross-session state file. Current phase status,
   Oracle infrastructure values, and the decisions log. Always current; trust it over memory.
2. `rebuild_plan/README.md` for architecture, the phase table, global constraints.
3. `rebuild_plan/00-WORKFLOW.md` for session and PR discipline.
4. The phase file you are executing, e.g. `rebuild_plan/03-new-repo-scaffold.md`.

The v1 repo is a read-only sibling at `../mlops_city_concierge/`. Read it freely as reference
material. **Never write to it, never run a git write command in it, not even once.**

## Hard constraints

- **No `langchain`, `langgraph`, or `mlflow`** anywhere in `app/`, `scripts/`, or
  `pyproject.toml`. Deleting the agent loop and the runtime model-registry coupling is the
  entire point of the rebuild. `make no-legacy-deps` enforces it; a docstring that merely
  *names* one of those libraries trips the grep, so describe them generically.
- **No `sys.path` hacks.** Provider SDKs directly.
- The composer may only emit `place_id`s that appeared in the candidate lists it was given.
  Enforced server-side in `app/pipeline/validate.py`, never by prompt hope.
- Model config comes from env or `configs/model.yaml` only. There is no registry in v2.
- Every env var the app reads must appear in `.env.example`;
  `tests/unit/test_env_example.py` fails the build on drift in either direction.

## Never fake a dependency to make a check pass

This project's verification gates are worth exactly as much as their honesty.

- Do **not** stub, mock, or fake a database, an API, or a service to turn a verification step
  green. An honest "deferred, not run" beats a green check that proves nothing.
- Unit tests may mock freely, that is what they are for. The rule is about **verification
  gates and e2e tests**. `tests/e2e/` must hit the real thing or skip loudly.
- When something cannot be verified yet, say so in **three** places: the PR body, the
  `rebuild_plan/PROGRESS.md` status row, and the phase file's task checkbox (`[~]`, not `[x]`).
- Report what actually ran. If three of four verification commands ran, say three of four and
  name the one that did not.

## Stack

Python 3.10+ (the venv resolves to 3.12), FastAPI + psycopg2 + pgvector, OpenAI SDK directly,
Vite + React for the frontend (phase 06). Postgres 18 + pgvector on one Oracle Ampere A1 box.

| Path | What lives there |
|---|---|
| `app/pipeline/` | stage functions: embed, filters, retrieve, validate, repair |
| `app/services/` | outbound: Google Routes v2, booking deep-links |
| `app/geo.py` | haversine + arrival-time chaining (shared by pipeline and services) |
| `app/config.py` | `get_settings()` (secrets), `get_model_config()` (model choice) |
| `app/db.py` | psycopg2 pool, `get_conn()` context manager |
| `alembic/` | one baseline migration for the slimmed schema |
| `scripts/` | data refresh path + `one_time_db_cleanup.sql` |

There is deliberately no module-level `settings` singleton. Call `get_settings()`.

## Commands

`uv` is the package manager. Never `pip install`, never `poetry` (that was v1).

```bash
uv sync                  # install; run after any pyproject change
uv add <pkg>             # add a dependency (note the decision in PROGRESS.md)
make check               # lint + typecheck + test + no-legacy-deps. The gate.
make test                # uv run pytest tests/ -v
make lint                # uv run ruff check .
make typecheck           # uv run mypy app/
make no-legacy-deps      # the langchain/langgraph/mlflow grep
make dev                 # uvicorn on :8000
make migrate             # alembic upgrade head
make stamp-head          # alembic stamp head (restored DB only, after the cleanup SQL)
```

Tests: `tests/unit/` runs anywhere, no network, no database. `tests/e2e/` **skips** unless
`DATABASE_URL` is set, and is deliberately unmocked. To run e2e once the box exists:

```bash
DATABASE_URL=postgresql://cc:...@127.0.0.1:5435/city_concierge uv run pytest tests/e2e -v
```

## Secrets: use them, do not ask for them

Every variable is documented in `.env.example`. Needed: `DATABASE_URL`, `OPENAI_API_KEY`,
`GOOGLE_PLACES_API_KEY` (ingest only), `GOOGLE_DIRECTIONS_API_KEY` (empty is fine, since the
Directions service falls back to haversine with no network).

- **Do not ask the user to paste a key.** Load it through `get_settings()`, or run the code
  and let `python-dotenv` + pydantic-settings read `.env`.
- **You cannot `cat` or `Read` a `.env*` file.** A permission rule denies it, including
  `.env.example`. That is expected, not a bug to work around. `Write` still works on
  `.env.example`. To learn what is configured, run code that loads it, e.g.
  `uv run python -c "from app.config import get_settings; print(bool(get_settings().openai_api_key))"`.
- **As of 2026-08-05 `city_concierge_v2/.env` does not exist.** The keys live in the v1
  repo's `.env`. Creating v2's `.env` is the user's step: copy `OPENAI_API_KEY`,
  `GOOGLE_PLACES_API_KEY` and `GOOGLE_DIRECTIONS_API_KEY` across, and add `DATABASE_URL`
  once the Oracle box is up. If a task genuinely needs a key and `.env` is still missing,
  say so once and continue with everything that does not depend on it.

## Phase workflow

One phase per session, one branch (`phase-NN-slug`), one PR. Never auto-merge; the user
merges. If a phase file's assumption turns out wrong, fix the phase file in the same PR and
add a line to `PROGRESS.md`'s decisions log, because later sessions rely on the plan being
truthful.

### 1. Codex review, every phase, before the PR is final

After a phase's implementation is done and `make check` passes, run a cross-AI review:

```bash
codex exec -s read-only -c 'sandbox_permissions=["disk-full-read-access"]' "<prompt>"
```

`disk-full-read-access` is required so Codex can read the v1 sibling repo and compare each
port against its original. Note that `codex exec review --base main` refuses a custom prompt,
so use plain `codex exec` and tell it to review `git diff main...HEAD` itself. It cannot run
pytest under a read-only sandbox; that is fine, we run the tests.

Ask for **bugs only** (correctness defects with file:line and a concrete failure scenario),
and explicitly tell it not to propose stylistic refactors. Name the intentional deviations
(dropped modules, replaced types) so it does not report them as defects.

Then triage each finding yourself. Do not implement on reflex:

- **Verify before agreeing.** Check the claim against the code and against v1. A finding that
  invents a caller or a scenario that does not exist gets rejected, with the evidence stated.
- **Fix what is right.** Commit it with the review as the stated origin.
- **Flag what is ambiguous.** If a finding turns on a product or priority call (fail open vs
  fail closed, strictness vs availability, scope for a later phase), do not decide it
  silently. Present it to the user with a recommendation and let them make the call.
- Record the outcome in `PROGRESS.md`'s decisions log and in the PR: what was fixed, what was
  rejected and why. A rejected finding needs its reasoning written down or the next session
  re-litigates it.

### 2. Hand off to the next phase

When a phase is fully finished, end your final message with a **copy-pasteable prompt** for a
fresh session, in a fenced block so the user can copy it in one action. It must contain:

- Which files to read first, in order, and what each one establishes.
- What the previous phase actually delivered, and what it deliberately did not.
- **Anything that is true but not written down anywhere yet:** an interface the next phase
  will import that differs from what its phase file assumes, a decision made mid-phase, a
  signature that changed. This is the part that matters most; the plan files will not have it.
- Known traps: what broke this phase, what almost broke it, what the next phase is likely to
  get wrong.
- Any deferred item from a previous phase that the next phase depends on.
- The exact verification commands the next phase must pass.

Keep it specific enough that a session with zero context can execute without asking the user
a clarifying question.

## Current blockers

Phase 02 (Oracle box + DB) is blocked on A1 "Out of host capacity", so **no database exists
anywhere in this project**. Anything requiring a live Postgres is deferred, not skipped, and
the deferred list is in `PROGRESS.md` under "Phase 03 deferred items". Do not work around
this with a local Postgres or a mock unless the user explicitly asks for one.
