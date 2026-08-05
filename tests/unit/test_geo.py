"""Geo and arrival-time chaining math."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.geo import (
    WALKING_SPEED_M_PER_MIN,
    chain_arrival_times,
    haversine_m,
    next_arrival_time,
    walking_time_min,
)
from app.pipeline.models import Stop

# Two real SF landmarks ~1.4 km apart, used as a sanity anchor for the
# haversine implementation.
FERRY_BUILDING = (37.7955, -122.3937)
TRANSAMERICA = (37.7952, -122.4028)

PID_A = "ChIJAAAAAAAAAAAAAAAAAAAAAA"
PID_B = "ChIJBBBBBBBBBBBBBBBBBBBBBB"
PID_C = "ChIJCCCCCCCCCCCCCCCCCCCCCC"


def _stop(place_id: str, **overrides) -> Stop:
    defaults = {
        "place_id": place_id,
        "name": "Somewhere",
        "rationale": "because",
        "source": "google_places",
        "planned_duration_min": 60,
        "slot": 0,
    }
    return Stop(**{**defaults, **overrides})


class TestHaversine:
    def test_zero_distance_for_identical_points(self):
        assert haversine_m(FERRY_BUILDING, FERRY_BUILDING) == 0.0

    def test_known_sf_distance(self):
        # Ferry Building to Transamerica Pyramid is roughly 800 m.
        assert 750 < haversine_m(FERRY_BUILDING, TRANSAMERICA) < 850

    def test_is_symmetric(self):
        forward = haversine_m(FERRY_BUILDING, TRANSAMERICA)
        backward = haversine_m(TRANSAMERICA, FERRY_BUILDING)
        assert forward == pytest.approx(backward)

    def test_one_degree_of_latitude_is_about_111_km(self):
        assert haversine_m((0.0, 0.0), (1.0, 0.0)) == pytest.approx(111_195, rel=0.001)

    def test_handles_antimeridian_without_going_the_long_way(self):
        # 179.9E to 179.9W is 0.2 degrees apart, not 359.8.
        distance = haversine_m((0.0, 179.9), (0.0, -179.9))
        assert distance == pytest.approx(22_239, rel=0.01)


class TestWalkingTime:
    def test_derives_minutes_from_distance_at_walking_speed(self):
        distance = haversine_m(FERRY_BUILDING, TRANSAMERICA)
        expected = distance / WALKING_SPEED_M_PER_MIN
        assert walking_time_min(*FERRY_BUILDING, *TRANSAMERICA) == pytest.approx(expected)


class TestNextArrivalTime:
    def test_adds_dwell_plus_walk(self):
        start = datetime(2026, 8, 5, 18, 0)
        prev = _stop(
            PID_A,
            arrival_time=start,
            planned_duration_min=90,
            latitude=FERRY_BUILDING[0],
            longitude=FERRY_BUILDING[1],
        )
        arrival = next_arrival_time(prev, *TRANSAMERICA)
        walk = walking_time_min(*FERRY_BUILDING, *TRANSAMERICA)
        assert arrival == start + timedelta(minutes=90 + walk)

    def test_raises_without_arrival_time(self):
        prev = _stop(PID_A, latitude=37.79, longitude=-122.39)
        with pytest.raises(ValueError, match="arrival_time must be set"):
            next_arrival_time(prev, *TRANSAMERICA)

    def test_raises_without_coordinates(self):
        prev = _stop(PID_A, arrival_time=datetime(2026, 8, 5, 18, 0))
        with pytest.raises(ValueError, match="coordinates must be set"):
            next_arrival_time(prev, *TRANSAMERICA)


class TestChainArrivalTimes:
    def test_empty_input(self):
        assert chain_arrival_times([], []) == []

    def test_preserves_first_arrival_and_chains_the_rest(self):
        start = datetime(2026, 8, 5, 18, 0)
        stops = [
            _stop(PID_A, arrival_time=start, planned_duration_min=90),
            _stop(PID_B, planned_duration_min=60),
            _stop(PID_C, planned_duration_min=30),
        ]
        chained = chain_arrival_times(stops, [12.0, 8.0])

        assert chained[0].arrival_time == start
        assert chained[1].arrival_time == start + timedelta(minutes=90 + 12)
        assert chained[2].arrival_time == start + timedelta(minutes=90 + 12 + 60 + 8)

    def test_does_not_mutate_the_input(self):
        start = datetime(2026, 8, 5, 18, 0)
        stops = [_stop(PID_A, arrival_time=start), _stop(PID_B)]
        chain_arrival_times(stops, [10.0])
        assert stops[1].arrival_time is None

    def test_extra_leg_durations_are_ignored(self):
        start = datetime(2026, 8, 5, 18, 0)
        stops = [_stop(PID_A, arrival_time=start, planned_duration_min=60), _stop(PID_B)]
        chained = chain_arrival_times(stops, [10.0, 99.0, 99.0])
        assert chained[1].arrival_time == start + timedelta(minutes=70)

    def test_raises_when_first_stop_has_no_arrival_time(self):
        with pytest.raises(ValueError, match=r"stops\[0\].arrival_time"):
            chain_arrival_times([_stop(PID_A), _stop(PID_B)], [10.0])

    def test_raises_on_too_few_leg_durations(self):
        # v1 raised IndexError here. Retiming an itinerary with a short leg
        # list is a caller bug, and it should say so.
        stops = [
            _stop(PID_A, arrival_time=datetime(2026, 8, 5, 18, 0)),
            _stop(PID_B),
            _stop(PID_C),
        ]
        with pytest.raises(ValueError, match="need at least 2 leg durations"):
            chain_arrival_times(stops, [10.0])

    def test_single_stop_needs_no_legs(self):
        start = datetime(2026, 8, 5, 18, 0)
        chained = chain_arrival_times([_stop(PID_A, arrival_time=start)], [])
        assert [s.arrival_time for s in chained] == [start]
