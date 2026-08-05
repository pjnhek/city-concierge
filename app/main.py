"""FastAPI application.

Phase 03 ships `/health` only. The pipeline endpoints land in phase 04.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.db import close_db_pool, get_conn

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    # The pool is created lazily on first use, so there is nothing to open here
    # -- but it must be closed, or a reload leaks every connection it opened.
    close_db_pool()


settings = get_settings()

app = FastAPI(title=settings.api_title, version=settings.api_version, lifespan=lifespan)


@app.get("/health")
def health() -> JSONResponse:
    """Liveness plus a real database round-trip.

    Reports 503 when the database is unreachable rather than 200-with-a-warning:
    this endpoint is what the reverse proxy and CI deploy step gate on, and an
    API that cannot retrieve is not serving, whatever the process status says.

    Deliberately NOT the v1 behavior of also checking a model registry. v2 has
    no registry, and v1's `/chat` returning 503 because MLflow was unreachable
    is one of the things this rebuild exists to delete.
    """
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception as exc:  # noqa: BLE001 - any failure here means "not ready"
        logger.warning("health check failed on database round-trip: %s", exc)
        return JSONResponse(status_code=503, content={"status": "degraded", "db": "error"})

    return JSONResponse(content={"status": "ok", "db": "ok"})
