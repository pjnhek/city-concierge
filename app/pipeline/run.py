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

from app.geo import haversine_m, seed_arrival_times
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
from app.pipeline.validate import (
    ValidationResult,
    closed_at_arrival,
    geographic_coherence,
    validate,
    walking_budget_respected,
)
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
    # What the ladder gave up, structurally. `caveats` already says all of this
    # in prose, but prose is not something a client can render as a badge or an
    # eval can check without string-matching English. Carried here so the
    # honesty story has a machine-readable half: phase 05's
    # `relaxation_reported` compares this list against the caveats the user
    # actually received, and phase 06 renders it.
    relaxations: list[Relaxation] = field(default_factory=list)
    llm_calls: int = 0
    # True when text was streamed to the client that the final itinerary no
    # longer matches -- a retry won, or stops were dropped and the narrative
    # was rewritten. The client must replace what it rendered, so this is
    # surfaced as its own SSE event rather than left as a convention nobody
    # reads. Found by a cross-AI review.
    narrative_superseded: bool = False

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


async def _hours_after_retiming(
    itinerary: Itinerary, seeded: dict[int, datetime | None]
) -> list[str]:
    """Re-check opening hours against the arrival times we will actually show.

    Validation runs BEFORE `retime`, because that is where a violation can
    still be repaired. But `retime` is exactly what changes the arrival times:
    a venue that was open at its estimated 22:45 can land at 23:10 once real
    walking legs are applied, ten minutes after it closes. Validating only the
    estimate means the itinerary we hand over was never checked at the times
    printed on it.

    Too late to repair by then -- substituting here would invalidate every
    later leg and need another routing call -- so this is a caveat, not a
    violation. Saying "check before you set out" is honest; saying nothing is
    the silent version of the same problem.

    Only stops whose time actually MOVED are re-checked, so the common case
    (routing agrees with the estimate) costs no query at all.
    """
    moved = [
        stop
        for stop in itinerary.stops
        if stop.arrival_time is not None and seeded.get(stop.slot) != stop.arrival_time
    ]
    if not moved:
        return []
    try:
        closed = await asyncio.to_thread(closed_at_arrival, moved)
    except Exception:  # noqa: BLE001 - same fail-open rule as the DB-backed checks
        _log.warning("post-routing hours re-check could not run", exc_info=True)
        return [
            "Real walking times shifted your arrival times and I could not re-check "
            "opening hours against them, so please confirm before you set out."
        ]
    return [
        f"{stop.name} may already be closed by the time you arrive "
        f"({stop.arrival_time:%H:%M}) once real walking times are counted."
        for stop in closed
    ]


def _distance(metres: float) -> str:
    """Walking distances the way a person says them."""
    if metres < 1000:
        return f"{round(metres / 50) * 50:.0f} m"
    return f"{metres / 1000:.1f} km"


def _walking_caveats(itinerary: Itinerary) -> list[str]:
    """Say so when the route is a longer walk than the user allowed for.

    `walking_budget_respected` and `geographic_coherence` both fire on this,
    and both were completely silent: they carry `slot=None`, so `repair` and
    the drop rule skip them, and neither is in `RETRY_WORTH_IT`, so nothing
    downstream acted on them either. The violation names reached `/chat/sync`
    as `unresolved_checks` and no rendered surface read them. Live, "dinner
    then dessert, I do not want to walk more than ten minutes total" produced
    a 1.2 km route against an 800 m budget, zero caveats, and a narrative that
    said "that keeps the night within your walking limit".

    Scored on the FINAL itinerary rather than on the earlier `ValidationResult`
    because dropping a stop changes the walk: a route that was over budget with
    three stops may be within it with two, and the caveat has to describe what
    actually shipped. Uses the same two scorers so there is one definition of
    "over budget".

    A caveat rather than a repair: fixing it means choosing different places,
    which is retrieval's decision and a whole round trip too late by here.
    """
    stops = itinerary.stops
    if len(stops) < 2:
        return []
    over_total = walking_budget_respected(itinerary) < 1.0
    over_leg = geographic_coherence(itinerary) < 1.0
    if not (over_total or over_leg):
        return []

    # Same rule the two scorers use: a leg with a missing coordinate is not
    # measurable, so it is left out rather than guessed at.
    legs: list[float] = []
    for a, b in zip(stops, stops[1:], strict=False):
        if a.latitude is None or a.longitude is None:
            continue
        if b.latitude is None or b.longitude is None:
            continue
        legs.append(haversine_m((a.latitude, a.longitude), (b.latitude, b.longitude)))
    if not legs:
        return []

    budget = itinerary.constraints.walking_budget_m
    if over_total:
        return [
            f"The walking between your stops comes to about {_distance(sum(legs))}, "
            f"which is further than the {_distance(budget)} you asked for."
        ]
    return [
        f"One leg of this route is about {_distance(max(legs))} on foot, which is a "
        f"longer walk than the others."
    ]


_PINNED_CAVEAT: dict[str, str] = {
    "temporal_coherence": "may not be open at the time this itinerary now starts",
    "constraints_satisfied": "no longer fits the budget or rating you asked for",
    "category_compliance": "is not the kind of place this stop now calls for",
    "category_compliance_strict": "is not the kind of place this stop now calls for",
}


def _pinned_slot_caveats(
    itinerary: Itinerary, spec: PlanSpec, validation: ValidationResult
) -> list[str]:
    """Say so when a slot the user kept has a problem nobody could fix.

    A pinned slot deliberately bypasses retrieval's filters -- including the
    opening-hours filter that is otherwise never relaxed -- because the user
    explicitly asked to keep that place. Honouring that is right. Doing it
    silently is not: a refinement that moves the evening to 23:00 can leave
    the kept dinner spot shut, `repair` is forbidden from substituting a
    pinned slot, and the retry cannot help either. Without this the itinerary
    just quietly schedules a closed restaurant. Found by a cross-AI review.
    """
    pinned = {s.index for s in spec.slots if s.keep_place_id is not None}
    if not pinned:
        return []
    names = {stop.slot: stop.name for stop in itinerary.stops}
    seen: set[tuple[int, str]] = set()
    out: list[str] = []
    for violation in validation.violations:
        if violation.slot not in pinned or violation.check not in _PINNED_CAVEAT:
            continue
        key = (violation.slot, _PINNED_CAVEAT[violation.check])
        if key in seen:
            continue
        seen.add(key)
        name = names.get(violation.slot, "the stop you kept")
        out.append(
            f"I kept {name} as you asked, but it {_PINNED_CAVEAT[violation.check]}."
        )
    return out


# Violations that mean "this is the wrong place" or "it is shut", rather than
# "this is a compromise". A stop still failing one of these after deterministic
# repair AND the bounded retry is dropped rather than shipped: recommending a
# pizza shop for a vegan dessert request, or a restaurant that closed an hour
# ago, is not a weaker answer than saying nothing, it is a worse one. Budget
# and rating misses are genuine compromises and still ship, with a caveat.
# (Product decision, 2026-08-05; see PROGRESS.md.)
DROP_ON_VIOLATION: frozenset[str] = frozenset(
    {"category_compliance", "category_compliance_strict", "temporal_coherence"}
)


# What a second composition can plausibly fix. Everything in DROP_ON_VIOLATION
# qualifies, because the alternative is losing the stop. `stop_count_satisfied`
# is here too and is NOT droppable: it means the composer simply omitted a slot
# that had candidates, which `repair` cannot fix (it substitutes, it cannot
# add) but a retry very much can. Leaving it out shipped a silently short
# itinerary for "dinner then drinks". Found by a cross-AI review.
RETRY_WORTH_IT: frozenset[str] = DROP_ON_VIOLATION | {"stop_count_satisfied"}


def _drop_unfixable_stops(
    itinerary: Itinerary, spec: PlanSpec, validation: ValidationResult
) -> tuple[Itinerary, list[str]]:
    """Remove stops nothing could fix, and say what went missing.

    A pinned slot is exempt: the user explicitly asked to keep that place, and
    `_pinned_slot_caveats` already explains its problem. Dropping it would
    overrule an instruction rather than honour it.
    """
    pinned = {s.index for s in spec.slots if s.keep_place_id is not None}
    doomed = {
        v.slot
        for v in validation.violations
        if v.check in DROP_ON_VIOLATION and v.slot is not None and v.slot not in pinned
    }
    if not doomed:
        return itinerary, []

    wanted = {s.index: s for s in spec.slots}
    caveats = []
    for slot in sorted(doomed):
        asked_for = wanted[slot].query_text if slot in wanted else "that stop"
        caveats.append(
            f"I could not find anywhere for {asked_for!r} that actually fits, so I left "
            f"it out rather than suggest somewhere unsuitable."
        )
    # Re-seed the chain. The arrival times were computed for the ORIGINAL stop
    # list, so they still carry the dwell time and the walk to places that are
    # no longer in the itinerary: dropping the middle of three stops left the
    # last one claiming 21:05 when the visitor really arrives around 20:05,
    # and dropping the FIRST stop pushed the whole evening an hour past the
    # start time the user asked for. `retime` does not rescue either case --
    # it preserves `stops[0].arrival_time` by contract, and it bails entirely
    # when fewer than two stops have coordinates.
    kept = seed_arrival_times(
        [stop for stop in itinerary.stops if stop.slot not in doomed], spec.start_time
    )
    # The narrative was written when those stops were still in the itinerary,
    # so it describes places that are no longer there. Leaving it would be a
    # worse lie than the one dropping them fixed: prose recommending a venue
    # the itinerary does not contain. It is rewritten deterministically rather
    # than regenerated, because regenerating costs a fourth model call and the
    # facts are already known.
    return (
        itinerary.model_copy(
            update={"stops": kept, "narrative": _narrative_for(kept, caveats)}
        ),
        caveats,
    )


def _account_for_short_itineraries(
    itinerary: Itinerary, spec: PlanSpec, unfilled: list[int]
) -> tuple[Itinerary, list[str]]:
    """Say so when a slot has no stop and nothing else has explained why.

    Three things can leave a slot empty. The relaxation ladder caveats its own
    (`slot_dropped`), and the drop rule below caveats and rewrites the prose
    for its own. The third is the composer, and it was silent: it can omit a
    slot outright, or name a `place_id` it was never offered, which `hydrate`
    drops before validation ever sees it. Either way the itinerary shipped
    short with no caveat, and the narrative -- written when the composer still
    believed in that stop -- went on describing a venue that is not there.
    That is the same "worse lie" the drop rule exists to prevent, reached
    through a different door, so it gets the same answer.

    Runs BEFORE the drop rule, so a stop that is about to be dropped is not
    also reported missing here; the drop rule then rewrites the prose again
    over its own surviving stops.
    """
    accounted = set(unfilled)
    present = {stop.slot for stop in itinerary.stops}
    missing = [
        slot for slot in spec.slots if slot.index not in accounted and slot.index not in present
    ]
    if not missing:
        return itinerary, []
    caveats = [
        f"I could not put together a stop for {slot.query_text!r}, so it is missing "
        f"from this itinerary."
        for slot in missing
    ]
    return (
        itinerary.model_copy(update={"narrative": _narrative_for(itinerary.stops, caveats)}),
        caveats,
    )


def _narrative_for(stops: list[Stop], drop_caveats: list[str]) -> str:
    """Plain prose for an itinerary the composer's own narrative no longer fits."""
    if not stops:
        return (
            "I could not find anything that genuinely fits what you asked for, so I "
            "would rather say so than send you somewhere unsuitable. "
            + " ".join(drop_caveats)
        )
    parts = []
    for position, stop in enumerate(stops):
        when = f" around {stop.arrival_time:%H:%M}" if stop.arrival_time else ""
        lead = "Start at" if position == 0 else "Then head to"
        parts.append(f"{lead} {stop.name}{when}.")
    return " ".join(parts) + " " + " ".join(drop_caveats)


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
            relaxations=list(retrieval.relaxations),
            llm_calls=llm_calls,
        )

    await emit("phase", {"phase": "composing"})

    streamed: list[str] = []

    async def stream_cb(text: str) -> None:
        streamed.append(text)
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

    def rank(result: ValidationResult) -> tuple[int, int]:
        """How bad an attempt is: costly violations first, then the raw count.

        Counting violations alone treats "you gave me one stop instead of two"
        as exactly equal to "this bar is $5 over budget", so a retry that
        fixed the missing stop and picked up one budget compromise TIED with
        the short itinerary and lost the tie-break -- the retry that
        `RETRY_WORTH_IT` had just paid a model call for was thrown away.
        `RETRY_WORTH_IT` is already the name for "the itinerary loses a stop
        unless this is fixed", so it is what ranks first. Found by a cross-AI
        review.
        """
        costly = sum(1 for v in result.violations if v.check in RETRY_WORTH_IT)
        return costly, len(result.violations)

    def remember(it: Itinerary, result: ValidationResult) -> None:
        nonlocal best
        if best is None or rank(result) < rank(best[1]):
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
        validation = validate(
            itinerary,
            spec,
            retrieval.candidates,
            retrieval.unfilled_slots,
            retrieval.relaxations,
        )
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
        validation = validate(
            itinerary,
            spec,
            retrieval.candidates,
            retrieval.unfilled_slots,
            retrieval.relaxations,
        )
        remember(itinerary, validation)
        if not validation.violations:
            break

        # Only spend the retry on something worth fixing. A violation we would
        # ship anyway (slightly over budget, a clumsily worded reason) is a
        # compromise, and paying a whole model call to re-litigate it buys the
        # user nothing but latency. Retry only when a stop is otherwise going
        # to be dropped, which is the case where a second opinion can still
        # save the itinerary.
        if not any(v.check in RETRY_WORTH_IT for v in validation.violations):
            break
        if attempt + 1 < MAX_COMPOSE_ATTEMPTS:
            extra_instructions = _retry_instructions(validation)

    if best is not None:
        itinerary, validation = best
    caveats += validation.caveats
    caveats += _pinned_slot_caveats(itinerary, spec, validation)
    itinerary, short_caveats = _account_for_short_itineraries(
        itinerary, spec, retrieval.unfilled_slots
    )
    caveats += short_caveats
    itinerary, dropped_caveats = _drop_unfixable_stops(itinerary, spec, validation)
    caveats += dropped_caveats
    caveats += _walking_caveats(itinerary)

    await emit("phase", {"phase": "routing"})
    seeded_arrivals = {s.slot: s.arrival_time for s in itinerary.stops}
    itinerary = await retime(itinerary)
    caveats += await _hours_after_retiming(itinerary, seeded_arrivals)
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
        relaxations=list(retrieval.relaxations),
        llm_calls=llm_calls,
        narrative_superseded=bool(streamed) and "".join(streamed) != itinerary.narrative,
    )
