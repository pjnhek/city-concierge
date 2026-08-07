"""FastAPI application: /health, /chat (SSE) and /chat/sync.

The transport lives here and nothing else does. `app/pipeline/run.py` holds
the sequence and emits plain (event, data) tuples; this module is the only
thing that knows what an SSE frame looks like, so the pipeline can be tested
as a function rather than through an HTTP client.

SSE over POST rather than EventSource: the request carries a message body and
a serialized prior itinerary, and EventSource is GET-only. The frontend uses
fetch + ReadableStream (phase 06).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.db import close_db_pool, get_conn
from app.pipeline.models import Itinerary, PlaceCard
from app.pipeline.run import PipelineResult, run_pipeline
from app.query_log import log_query
from app.ratelimit import client_address, get_rate_limiter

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


def enforce_chat_rate_limit(http_request: Request) -> None:
    """Refuse a turn that is over the daily cap, in the shape the client expects.

    `HTTPException` is the mechanism on purpose: FastAPI renders it as
    `{"detail": ...}` with the headers attached, which is exactly the contract
    `rebuild_plan/07-deploy.md` task 7 pinned and exactly what
    `frontend/src/api/chat.ts` classifies as `rate_limited`. A limiter that
    answered 503, or 429 with a validation-shaped body, would land in the
    generic fault register and waste the countdown state the client already
    implements.

    **Called from the handler body, not as a `Depends`.** As a dependency this
    ran BEFORE Pydantic validated `ChatRequest`, so a request that could never
    reach the pipeline still consumed the budget: 300 posts of `{}` each
    returned 422 and each spent one of the day's 300 itineraries, closing the
    door on every real visitor until midnight UTC for the price of a malformed
    body. Counting here means the counters only ever move for a request that
    is actually about to spend money.

    (A raw-request flood is a different problem with a different answer -- the
    reverse proxy -- and this cap has never been the control for it.)

    Called from `/chat` **and** `/chat/sync`: they run the same pipeline and
    spend the same money, so capping only the one the browser uses would leave
    the cheaper door to the same key wide open.
    """
    refusal = get_rate_limiter().check(
        client_address(
            http_request.client.host if http_request.client else None,
            http_request.headers.get("x-forwarded-for"),
            trust_proxy=get_settings().trust_proxy_headers,
        ),
        datetime.now(timezone.utc),
    )
    if refusal is None:
        return

    raise HTTPException(
        status_code=429,
        detail=refusal.detail,
        headers={"Retry-After": str(refusal.retry_after_seconds)},
    )


class ChatRequest(BaseModel):
    """Compatible in spirit with v1's body.

    `conversation_state` is the serialized prior `Itinerary`, opaque to the
    client and round-tripped verbatim. Keeping the whole itinerary rather than
    a session id means the server holds no per-user state, which is what lets
    the box run one process with no cache.
    """

    message: str
    history: list[dict] = Field(default_factory=list)
    conversation_state: Itinerary | None = None


def _sse(event: str, data: dict) -> str:
    """One SSE frame.

    `json.dumps` with no newlines in the payload is what keeps a frame a
    frame: a raw newline inside `data:` would terminate the event early, and
    narrative text is full of them.
    """
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def _itinerary_payload(result: PipelineResult) -> dict:
    """The itinerary event: stops plus the display fields the frontend needs."""
    return {
        "stops": [
            PlaceCard(
                slot=stop.slot,
                place_id=stop.place_id,
                name=stop.name,
                address=stop.address,
                rating=stop.rating,
                price_level=stop.price_level,
                primary_type=stop.primary_type,
                latitude=stop.latitude,
                longitude=stop.longitude,
                arrival_time=stop.arrival_time,
                rationale=stop.rationale,
                booking_url=stop.booking_url,
                booking_provider=stop.booking_provider,
            ).model_dump(mode="json")
            for stop in result.itinerary.stops
        ],
        "narrative": result.itinerary.narrative,
    }


def _done_payload(result: PipelineResult) -> dict:
    return {
        "conversation_state": result.itinerary.model_dump(mode="json"),
        "caveats": result.caveats,
        "unresolved_checks": result.violations,
        # The same information as the relaxation caveats above, in a shape a
        # client can act on. `caveats` stays the user-facing text; this is the
        # structured half, so the frontend does not have to parse English to
        # know which stop was widened and the eval harness can check that the
        # two agree.
        "relaxations": [r.model_dump(mode="json") for r in result.relaxations],
    }


@app.post("/chat")
async def chat(request: ChatRequest, http_request: Request) -> StreamingResponse:
    """Stream the pipeline as it runs.

    Errors become a terminal `error` event rather than an HTTP status, because
    by the time one can happen the response has already started with 200 and
    the status line is long gone. A client that has seen `phase` frames must
    be told what went wrong in-band.
    """
    # First statement, and after validation by construction: `request` is
    # already a parsed ChatRequest by the time this line runs. The 429 is still
    # a real status here because nothing has been written to the wire yet --
    # unlike the in-band `error` event above, which exists precisely because
    # once the stream starts the status line is gone.
    enforce_chat_rate_limit(http_request)

    async def event_stream() -> AsyncIterator[str]:
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def emit(event: str, data: dict) -> None:
            await queue.put(_sse(event, data))

        async def drive() -> None:
            try:
                result = await run_pipeline(
                    request.message,
                    request.conversation_state,
                    datetime.now(timezone.utc),
                    emit,
                )
                if result.narrative_superseded:
                    # The prose the client streamed and rendered is not the
                    # prose that belongs to this itinerary. Telling it to
                    # replace the text is the only honest option: leaving
                    # both on screen describes an evening we are not
                    # recommending.
                    await queue.put(
                        _sse("narrative_replaced", {"text": result.itinerary.narrative})
                    )
                await queue.put(_sse("itinerary", _itinerary_payload(result)))
                await queue.put(_sse("done", _done_payload(result)))
                await log_query(request.message, result)
            except Exception as exc:  # noqa: BLE001 - must reach the client in-band
                logger.exception("chat pipeline failed")
                await queue.put(_sse("error", {"detail": str(exc)}))
            finally:
                await queue.put(None)

        task = asyncio.create_task(drive())
        try:
            while (frame := await queue.get()) is not None:
                yield frame
        finally:
            # A client that disconnects mid-stream must not leave the pipeline
            # running: it holds a pooled DB connection and an open model
            # request. Cancelling is not enough on its own -- cancellation is
            # cooperative, so the task is still live at this point and would
            # otherwise be reaped later with "Task exception was never
            # retrieved". Await it to completion, and swallow whatever it
            # raises on the way down: the client is already gone, so there is
            # nobody left to tell.
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Caddy and nginx both buffer proxied responses by default, which
            # turns a stream into one big response at the end.
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/chat/sync")
async def chat_sync(request: ChatRequest, http_request: Request) -> JSONResponse:
    """The same pipeline, one JSON response. For tests and the eval harness.

    Deliberately the same `run_pipeline` call rather than a parallel
    implementation: v1's eval harness re-implemented the production message
    threading and diverged from it twice.
    """
    enforce_chat_rate_limit(http_request)

    try:
        result = await run_pipeline(
            request.message, request.conversation_state, datetime.now(timezone.utc)
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("chat/sync pipeline failed")
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    await log_query(request.message, result)
    return JSONResponse(
        content={
            "itinerary": _itinerary_payload(result),
            **_done_payload(result),
            "llm_calls": result.llm_calls,
        }
    )
