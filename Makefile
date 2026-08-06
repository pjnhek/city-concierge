.PHONY: install lint typecheck test check no-legacy-deps dev migrate stamp-head \
	eval eval-retrieval eval-compose eval-e2e eval-freeze eval-gates

install:
	uv sync

lint:
	uv run ruff check .

format:
	uv run ruff format .

typecheck:
	uv run mypy app/

test:
	uv run pytest tests/ -v

# The v2 architecture is defined as much by what it does not import as by what
# it does. Any hit here is a port that was not finished.
no-legacy-deps:
	@! grep -rEn "langchain|langgraph|mlflow" app/ scripts/ pyproject.toml \
		|| (echo "FAIL: legacy imports found above" && exit 1)
	@echo "OK: no langchain/langgraph/mlflow references"

check: lint typecheck test no-legacy-deps

dev:
	uv run uvicorn app.main:app --reload --port 8000

migrate:
	uv run alembic upgrade head

# One-time, against the already-populated Oracle DB: run the cleanup SQL first,
# then record the baseline as satisfied. See rebuild_plan/03-new-repo-scaffold.md.
stamp-head:
	uv run alembic stamp head

# --- evals --------------------------------------------------------------------
#
# Deliberately NOT part of `make check`. Every layer needs DATABASE_URL and a
# real OPENAI_API_KEY, and `make check` has to stay runnable on a laptop with
# neither -- that is what keeps tests/unit honest about being unit tests.
# CI wiring is phase 07; see evals/README.md for why layer 1 is the only one
# cheap enough to run per-PR.
#
# Run as modules, never as files: `-m` is what puts the repo root on sys.path
# without a sys.path hack, and `evals` is deliberately not a packaged module.

eval-retrieval:
	uv run python -m evals.run_retrieval

eval-compose:
	uv run python -m evals.run_compose --runs 3

eval-e2e:
	uv run python -m evals.run_e2e

eval-gates:
	uv run python -m evals.check_gates

# Re-derive both frozen fixtures. A deliberate step with a reviewable diff:
# "the expected answers changed" and "the pipeline got worse" must never be
# able to arrive as the same number.
eval-freeze:
	uv run python -m evals.freeze_golden
	uv run python -m evals.freeze_compose

eval: eval-retrieval eval-compose eval-e2e eval-gates
