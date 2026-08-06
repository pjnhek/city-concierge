"""Reconcile itinerary arrival_times against real routing durations.

Ported from v1's `retime` graph node (`app/agent/graph.py`): the step that
ran once a plan was finalized to swap the haversine-based `arrival_time`
estimates baked in earlier for real Google Directions durations. v2 has no
graph to hang a node off of, so this becomes a plain async pipeline stage
that the composer calls once, directly, with no revision loop around it.

One deliberate behavioral change from v1. v1's node was all-or-nothing: it
bailed to a no-op -- keeping every haversine estimate -- unless EVERY stop
had coordinates (`len(coords) != len(state.stops)`). Here, stops are
collected for routing in itinerary order, and a stop missing a coordinate is
simply skipped rather than treated as a wall that stops collection: whatever
geocoded run remains gets routed and re-chained, and every stop outside that
run -- including any without coordinates -- comes back exactly as it went
in. A single place missing lat/lng (a hydration gap, not a routing failure)
should not throw away real routing for every OTHER stop in the itinerary.
See `retime`'s docstring for the exact rule, and
tests/unit/test_retime.py::TestMissingCoordinates for what it means in
practice, including the case where the itinerary's very first stop is the
one missing coordinates.
"""

from __future__ import annotations

import logging

from app.geo import chain_arrival_times
from app.pipeline.models import Itinerary, Stop
from app.services.directions import DEFAULT_MODE, route_legs

_log = logging.getLogger(__name__)


def _fold_skipped_dwell(
    stops: list[Stop], geocoded_indices: list[int], leg_durations_min: list[float]
) -> list[float]:
    """Add back the dwell time of stops that were skipped for lack of coordinates.

    Leg i runs from `geocoded_indices[i]` to `geocoded_indices[i + 1]`. Every
    stop strictly between them is one we could not route through but the user
    still visits, so its planned duration belongs in that leg.
    """
    out: list[float] = []
    for i, duration in enumerate(leg_durations_min[: len(geocoded_indices) - 1]):
        start, end = geocoded_indices[i], geocoded_indices[i + 1]
        skipped = sum(stop.planned_duration_min for stop in stops[start + 1 : end])
        out.append(duration + skipped)
    return out


async def retime(itinerary: Itinerary) -> Itinerary:
    """Best-effort reconciliation of arrival_times against real routing.

    Only stops carrying both latitude and longitude take part. They are
    collected in itinerary order -- a stop missing a coordinate is skipped,
    not a wall that stops collection -- and that geocoded run (which may be
    shorter than `itinerary.stops`, and need not start at index 0) is what
    gets routed and re-chained via `chain_arrival_times`. Every other stop
    comes back exactly as it went in: same arrival_time (a prior haversine
    estimate, or None), same everything else.

    Never raises. `route_legs` is documented to never raise (see
    app/services/directions.py), but this stage does not lean on that
    guarantee at its own boundary: any exception here -- most realistically
    `chain_arrival_times` rejecting too few legs, or finding the first
    geocoded stop has no arrival_time to chain from -- is caught, logged,
    and answered with the input itinerary, unchanged (same object; there is
    nothing to copy when nothing changed). "Failure" means "keep the
    haversine estimates already on the stops", never a broken response.
    """
    geocoded_indices: list[int] = []
    geocoded_stops: list[Stop] = []
    coords: list[tuple[float, float]] = []
    for i, stop in enumerate(itinerary.stops):
        if stop.latitude is not None and stop.longitude is not None:
            geocoded_indices.append(i)
            geocoded_stops.append(stop)
            coords.append((stop.latitude, stop.longitude))

    if len(geocoded_stops) < 2:
        return itinerary  # nothing to chain a leg between

    try:
        result = await route_legs(coords, mode=DEFAULT_MODE)
        leg_durations_min = [leg.duration_s / 60 for leg in result.legs]
        # A stop we skipped for lack of coordinates still takes time to visit.
        # `chain_arrival_times` only sees the geocoded run, so it would credit
        # the dwell of the geocoded predecessor and silently drop the skipped
        # stop's: A (30 min) -> B (no coords, 60 min) -> C would put C an hour
        # before B is finished. Fold the missing dwell into the leg that
        # spans it. Found by a cross-AI review.
        leg_durations_min = _fold_skipped_dwell(
            itinerary.stops, geocoded_indices, leg_durations_min
        )
        retimed_run = chain_arrival_times(geocoded_stops, leg_durations_min)
        new_stops = list(itinerary.stops)
        for index, retimed_stop in zip(geocoded_indices, retimed_run, strict=True):
            new_stops[index] = retimed_stop
    except Exception as e:  # noqa: BLE001 - non-fatal by contract, see docstring
        _log.warning("retime: could not apply real routing durations, keeping estimates: %s", e)
        return itinerary

    # Surfaces whether the arrival times just applied came from real routing
    # or route_legs' own haversine fallback, so an operator (or a caller that
    # cares) can tell without retime growing a second return value.
    _log.info(
        "retime: applied %s durations to %d/%d stops",
        result.source,
        len(geocoded_stops),
        len(itinerary.stops),
    )
    return itinerary.model_copy(update={"stops": new_stops})


__all__ = ["retime"]
