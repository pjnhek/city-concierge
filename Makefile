.PHONY: install lint typecheck test check no-legacy-deps dev migrate stamp-head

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
