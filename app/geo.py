"""Pure geo/timing math. No LLM, no DB, no network.

Ported from v1 `app/agent/planning.py`. Lives at `app/` level rather than
under `pipeline/` or `services/` because both need it — `pipeline/validate.py`
measures leg distances and `services/directions.py` falls back to haversine
when no Directions key is configured — and neither is a parent of the other.

v1's `remaining_walking_budget_m` and `suggested_radius_m` are not ported:
both took the graph state and existed to size the *next* tool call in the
agent loop. v2 retrieves once, in parallel.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from math import asin, cos, radians, sin, sqrt

from app.pipeline.models import Stop

WALKING_SPEED_M_PER_MIN = 80.0  # ~3 mph, casual pace

EARTH_RADIUS_M = 6_371_000


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in meters between two (lat, lon) pairs."""
    lat1, lon1 = map(radians, a)
    lat2, lon2 = map(radians, b)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return EARTH_RADIUS_M * 2 * asin(sqrt(h))


def walking_time_min(a_lat: float, a_lng: float, b_lat: float, b_lng: float) -> float:
    return haversine_m((a_lat, a_lng), (b_lat, b_lng)) / WALKING_SPEED_M_PER_MIN


def next_arrival_time(prev_stop: Stop, next_lat: float, next_lng: float) -> datetime:
    """Arrival at the next stop, deriving travel time from straight-line distance."""
    if prev_stop.arrival_time is None:
        raise ValueError("prev_stop.arrival_time must be set before chaining")
    if prev_stop.latitude is None or prev_stop.longitude is None:
        raise ValueError("prev_stop coordinates must be set before chaining")
    walk = walking_time_min(prev_stop.latitude, prev_stop.longitude, next_lat, next_lng)
    return prev_stop.arrival_time + timedelta(minutes=prev_stop.planned_duration_min + walk)


def chain_arrival_times(stops: list[Stop], leg_durations_min: list[float]) -> list[Stop]:
    """Re-chain arrival times from explicit per-leg travel minutes.

    Unlike `next_arrival_time`, travel time is taken as data — this is what the
    retime stage uses to apply real Google Directions durations.
    `stops[0].arrival_time` is the user's start time and is preserved.
    `leg_durations_min[i]` is the travel time from `stops[i]` to `stops[i+1]`.

    Returns a new list of copies; the input is not mutated.
    """
    if not stops:
        return []
    if stops[0].arrival_time is None:
        raise ValueError("stops[0].arrival_time must be set before chaining")
    if len(leg_durations_min) < len(stops) - 1:
        raise ValueError(
            f"need at least {len(stops) - 1} leg durations for {len(stops)} stops, "
            f"got {len(leg_durations_min)}"
        )

    out = [stops[0].model_copy()]
    cursor = stops[0].arrival_time
    for i in range(1, len(stops)):
        cursor = cursor + timedelta(
            minutes=stops[i - 1].planned_duration_min + leg_durations_min[i - 1]
        )
        out.append(stops[i].model_copy(update={"arrival_time": cursor}))
    return out
