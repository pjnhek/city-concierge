"""Write each request to `user_query_log`. Best effort, never on the hot path.

Ports v1's behavior, with one thing put right. v1 declared this table, wrote
the insert, and shipped: the phase-01 rescue found it holding **zero rows**
after the entire life of the project. So the value here is not the code, it
is that the table now actually receives something -- which is why the insert
is verified by an e2e test against a real database rather than only mocked.

Failure is swallowed on purpose. Telemetry that can take down a request is
worse than no telemetry, and this runs after the user already has their
answer.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.db import get_conn

if TYPE_CHECKING:  # pragma: no cover
    from app.pipeline.run import PipelineResult

_log = logging.getLogger(__name__)

_INSERT = """
    INSERT INTO user_query_log (message, requested_primary_types, num_stops, rag_label)
    VALUES (%s, %s, %s, %s)
"""


def _insert(message: str, types: list[str], num_stops: int | None, label: str) -> None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(_INSERT, [message, types, num_stops, label])
        conn.commit()


def outcome_label(result: PipelineResult) -> str:
    """A coarse label for how the request went, for later analysis.

    Deliberately about the OUTCOME rather than the mechanics: "did the user
    get what they asked for" is the question worth being able to answer later,
    and it is the one phase 05's evals will want to slice on.
    """
    if not result.has_itinerary:
        return "no_itinerary"
    if result.violations:
        return "shipped_with_violations"
    if result.caveats:
        return "shipped_with_caveats"
    return "clean"


async def log_query(message: str, result: PipelineResult) -> None:
    """Record one request. Never raises, never blocks the event loop."""
    try:
        await asyncio.to_thread(
            _insert,
            message,
            list(result.spec.constraints.requested_primary_types),
            len(result.itinerary.stops) or None,
            outcome_label(result),
        )
    except Exception:  # noqa: BLE001 - telemetry must never fail a served request
        _log.warning("user_query_log insert failed; continuing", exc_info=True)
