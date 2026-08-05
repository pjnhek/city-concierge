"""The pipeline, assembled: parse -> retrieve -> compose -> validate/repair -> retime.

Kept out of `app/main.py` so the sequence can be tested as a function rather
than through an HTTP client, and so the SSE encoding stays a transport
concern. `main.py` turns the events below into `text/event-stream`; nothing
here knows what SSE is.

THE CALL BUDGET is the property this file exists to protect. v1 spent three
to eight sequential model calls per request because the model was driving the
tool loop. v2 spends two: parse and compose. A third is possible and bounded
-- ONE compose retry when deterministic repair could not clear a violation --
and there is no code path to a fourth. That is not an optimisation, it is the
architecture: `MAX_COMPOSE_ATTEMPTS = 2` is the loop that replaced the loop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from app.geo import seed_arrival_times
from app.pipeline.compose import compose_itinerary
from app.pipeline.models import Itinerary, PlanSpec, Relaxation, Stop
from app.pipeline.parse import parse_request
from app.pipeline.repair import repair
from app.pipeline.retime import retime
from app.pipeline.retrieve import (
    get_details_many,
    retrieve_candidates,
    unenforceable_dietary,
)
from app.pipeline.validate import ValidationResult, validate
from app.services.booking import propose_booking_from_details

_log = logging.getLogger(__name__)

# One initial composition plus at most one retry. Never a loop: a second
# retry has never been the difference between a good answer and a bad one,
# and it is exactly how v1's latency got away from it.
MAX_COMPOSE_ATTEMPTS = 2

Emit = Callable[[str, dict], Awaitable[None]]


@dataclass
class PipelineResult:
    itinerary: Itinerary
    spec: PlanSpec
    caveats: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    llm_calls: int = 0

    @property
    def has_itinerary(self) -> bool:
        return bool(self.itinerary.stops)


async def _noop(event: str, data: dict) -> None:  # pragma: no cover - default sink
    return None


def _caveat_for(relaxation: Relaxation) -> str:
    """Turn an internal relaxation into a sentence for the user.

    The detail text is already written in the user's terms by `relax`; this
    only attaches which stop it applied to, because "I looked a bit beyond the
    Mission" is ambiguous in a three-stop itinerary.
    """
    return f"For stop {relaxation.slot + 1}, I {relaxation.detail}."


async def _enrich_bookings(itinerary: Itinerary) -> list[Stop]:
    """Attach booking deep-links. One query for the whole itinerary.

    Never fatal: a missing booking URL costs the user one click, and taking
    the request down for it would trade a complete answer for no answer.
    """
    if not itinerary.stops:
        return []
    try:
        details = await asyncio.to_thread(
            get_details_many, [stop.place_id for stop in itinerary.stops]
        )
    except Exception:  # noqa: BLE001 - enrichment is optional by design
        _log.warning("booking enrichment failed; returning stops unlinked", exc_info=True)
        return list(itinerary.stops)

    out: list[Stop] = []
    for stop in itinerary.stops:
        place = details.get(stop.place_id)
        if place is None or stop.arrival_time is None:
            out.append(stop)
            continue
        try:
            proposal = propose_booking_from_details(
                place, stop.arrival_time, itinerary.constraints.party_size or 2
            )
        except Exception:  # noqa: BLE001
            _log.debug("booking link failed for %s", stop.place_id, exc_info=True)
            out.append(stop)
            continue
        out.append(
            stop.model_copy(
                update={
                    "booking_url": proposal.booking_url,
                    "booking_provider": proposal.provider,
                }
            )
        )
    return out


def _retry_instructions(validation: ValidationResult) -> str:
    lines = [
        "Your previous answer had problems the server could not fix by substitution.",
        "Fix them and answer again, still choosing only from the candidate lists above:",
    ]
    lines += [
        f"  - slot {v.slot}: {v.detail}" if v.slot is not None else f"  - {v.detail}"
        for v in validation.violations
    ]
    return "\n".join(lines)


async def run_pipeline(
    message: str,
    prior: Itinerary | None,
    now: datetime,
    emit: Emit = _noop,
) -> PipelineResult:
    """Run one request end to end, emitting progress events as it goes."""
    caveats: list[str] = []
    llm_calls = 0

    await emit("phase", {"phase": "parsing"})
    spec = await parse_request(message, prior, now)
    llm_calls += 1

    await emit("phase", {"phase": "retrieving"})
    retrieval = await retrieve_candidates(spec)

    # The map can start drawing before the composer has written a word.
    for slot in sorted(retrieval.candidates):
        await emit(
            "candidates",
            {
                "slot": slot,
                "places": [
                    {"place_id": c.place_id, "name": c.name, "lat": c.lat, "lng": c.lng}
                    for c in retrieval.candidates[slot]
                ],
            },
        )

    caveats += [_caveat_for(r) for r in retrieval.relaxations]
    for term in unenforceable_dietary(spec.slots):
        # Honesty about the limits of the data, not just of the search: there
        # is no column for halal or gluten-free, so the request only biased
        # the ranking. Saying "I found you halal food" would be a claim the
        # schema cannot support.
        caveats.append(
            f"I could not verify {term} options from our data, so please check with the venue."
        )

    if not retrieval.candidates:
        # Nothing anywhere. An empty-shell itinerary would be worse than an
        # honest no.
        await emit("phase", {"phase": "composing"})
        return PipelineResult(
            itinerary=Itinerary(constraints=spec.constraints),
            spec=spec,
            caveats=caveats,
            llm_calls=llm_calls,
        )

    await emit("phase", {"phase": "composing"})

    async def stream_cb(text: str) -> None:
        await emit("delta", {"text": text})

    itinerary = Itinerary(constraints=spec.constraints)
    validation = ValidationResult()
    extra_instructions: str | None = None
    # The retry is a second OPINION, not a replacement. A model told "your
    # last answer had problems" can easily come back with different, worse
    # problems, and shipping the newer answer purely because it is newer would
    # make the retry a coin flip that sometimes costs quality. Keep whichever
    # attempt validated best; ties go to the earlier one, whose narrative is
    # the one the user already watched stream.
    best: tuple[Itinerary, ValidationResult] | None = None

    def remember(it: Itinerary, result: ValidationResult) -> None:
        nonlocal best
        if best is None or len(result.violations) < len(best[1].violations):
            best = (it, result)

    for attempt in range(MAX_COMPOSE_ATTEMPTS):
        itinerary = await compose_itinerary(
            message,
            spec,
            retrieval.candidates,
            relaxations=retrieval.relaxations,
            unfilled_slots=retrieval.unfilled_slots,
            stream_cb=stream_cb if attempt == 0 else None,
            extra_instructions=extra_instructions,
        )
        llm_calls += 1

        # The composer is not asked for times, so the stops arrive untimed.
        # Seed them before validating: the opening-hours check has nothing to
        # check without an arrival time, and would silently pass everything.
        itinerary = itinerary.model_copy(
            update={"stops": seed_arrival_times(itinerary.stops, spec.start_time)}
        )

        await emit("phase", {"phase": "validating"})
        validation = validate(itinerary, spec, retrieval.candidates, retrieval.unfilled_slots)
        remember(itinerary, validation)
        if not validation.violations:
            break

        # Deterministic repair first, always. It costs nothing and fixes the
        # common case (one stop closed, one wrong category).
        # repair's own "what I could not fix" list is deliberately discarded:
        # the re-validation below is authoritative, and it also catches the
        # violations the repair itself introduced, which repair cannot know
        # about.
        itinerary, _unfixed = repair(
            itinerary, validation.violations, retrieval.candidates, spec
        )
        # A substituted stop comes back untimed too, and its dwell time shifts
        # everything after it, so the whole chain is re-seeded rather than
        # patched.
        itinerary = itinerary.model_copy(
            update={"stops": seed_arrival_times(itinerary.stops, spec.start_time)}
        )
        # Re-validate rather than trusting the repair: swapping a stop can fix
        # the violation it targeted and break a neighbouring leg's walk.
        validation = validate(itinerary, spec, retrieval.candidates, retrieval.unfilled_slots)
        remember(itinerary, validation)
        if not validation.violations:
            break

        if attempt + 1 < MAX_COMPOSE_ATTEMPTS:
            extra_instructions = _retry_instructions(validation)

    if best is not None:
        itinerary, validation = best
    caveats += validation.caveats

    await emit("phase", {"phase": "routing"})
    itinerary = await retime(itinerary)
    itinerary = itinerary.model_copy(update={"stops": await _enrich_bookings(itinerary)})

    if retrieval.unfilled_slots:
        # Already described per-slot by the ladder's slot_dropped relaxation;
        # this is the itinerary-level consequence, stated plainly.
        caveats.append(
            f"I could only fill {len(itinerary.stops)} of the "
            f"{len(spec.slots)} stops you asked for."
        )

    return PipelineResult(
        itinerary=itinerary,
        spec=spec,
        caveats=caveats,
        violations=[v.check for v in validation.violations],
        llm_calls=llm_calls,
    )
