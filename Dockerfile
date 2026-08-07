# City Concierge v2 API.
#
# Built ON the target box, not in CI. The A1 is arm64 and GitHub's runners are
# x86, so building in CI means QEMU emulation or a multi-arch buildx setup, and
# for a single-box deploy that is all cost and no benefit. Apple Silicon is also
# arm64, which is why a local `docker build` here is a real test of the target
# architecture rather than an approximation.
#
# Two stages so the runtime image carries no build toolchain and no uv.

FROM python:3.12-slim AS builder

# uv by pinned digest-free version rather than `pip install uv`: this image is
# rebuilt on the box on every deploy, and a floating installer is the kind of
# thing that turns a deploy into a debugging session.
COPY --from=ghcr.io/astral-sh/uv:0.9.29 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies resolve from the lockfile in their own layer, so an app-code
# change does not re-resolve them. `--frozen` fails rather than silently
# updating the lock: a deploy is the worst possible moment to learn that a
# transitive pin moved.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY configs ./configs
RUN uv sync --frozen --no-dev


FROM python:3.12-slim AS runtime

# libpq for psycopg2-binary's runtime, curl for the healthcheck. Nothing else:
# no compiler, no uv, no lockfile.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/*

# Non-root. The container reaches Postgres over the compose network and writes
# nothing to disk, so it has no reason to hold root.
RUN useradd --create-home --uid 10001 app

WORKDIR /app

COPY --from=builder --chown=app:app /app /app

# The venv's bin first, so `uvicorn` and `alembic` resolve without `uv run` --
# which matters for `docker compose exec api alembic upgrade head` in deploy.sh.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app

EXPOSE 8000

# /health does a real database round-trip and returns 503 when it cannot, so
# this is a readiness signal and not just "the process is up".
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# One worker on purpose. app/ratelimit.py keeps its counters in process, and
# the box is a 2-OCPU A1 whose bottleneck is provider latency on two model
# calls that cannot be parallelised -- not CPU. A second worker would double
# the effective daily cap without making anything faster.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
