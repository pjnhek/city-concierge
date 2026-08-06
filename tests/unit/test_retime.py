"""Tests for the retime pipeline stage: real-routing reconciliation of
arrival_times, and its non-fatal-failure contract.

`route_legs` itself is already exhaustively tested in test_directions.py (key
handling, timeouts, malformed bodies, transit/drive stitching). These tests
exercise retime's OWN logic on top of it: which stops feed route_legs, how
its result gets folded back onto the itinerary, and what "never raises"
actually swallows. Where a fake stands in for something, it is always
`route_legs` (monkeypatched the same way test_directions.py fakes
`httpx.AsyncClient.post`) -- `chain_arrival_times` runs for real throughout,
because the itinerary-math correctness is the thing worth proving here.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.geo import WALKING_SPEED_M_PER_MIN, haversine_m
from app.pipeline.models import Itinerary, Stop
from app.pipeline.retime import retime
from app.services.directions import DirectionsLeg, DirectionsResult

PID_A = "ChIJAAAAAAAAAAAAAAAAAAAAAA"
PID_B = "ChIJBBBBBBBBBBBBBBBBBBBBBB"
PID_C = "ChIJCCCCCCCCCCCCCCCCCCCCCC"

# Real SF points, spread out enough that haversine legs are unambiguous.
FERRY_BUILDING = (37.7955, -122.3937)
TRANSAMERICA = (37.7952, -122.4028)
COIT_TOWER = (37.8024, -122.4058)

START = datetime(2026, 8, 5, 18, 0)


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


def _geocoded_stop(place_id: str, coords: tuple[float, float], **overrides) -> Stop:
    lat, lng = coords
    return _stop(place_id, latitude=lat, longitude=lng, **overrides)


def _fake_route_legs(legs: list[DirectionsLeg], source: str = "google", calls: list | None = None):
    """A monkeypatch target for `app.pipeline.retime.route_legs`.

    Ignores real routing entirely and returns exactly `legs`, so a test can
    assert on retime's handling of a *given* DirectionsResult without going
    through httpx or the fallback formula. `calls`, if passed, records
    (stops, mode) for each invocation so a test can assert on what retime
    actually asked to be routed.
    """

    async def _route_legs(stops: list[tuple[float, float]], mode: str = "walk") -> DirectionsResult:
        if calls is not None:
            calls.append((list(stops), mode))
        return DirectionsResult(
            legs=legs,
            total_duration_s=sum(leg.duration_s for leg in legs),
            mode=mode,
            source=source,
        )

    return _route_legs


class TestAppliesRoutingDurations:
    async def test_google_legs_chain_arrival_times_in_order(self, monkeypatch):
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START, planned_duration_min=90),
            _geocoded_stop(PID_B, TRANSAMERICA, planned_duration_min=45),
            _geocoded_stop(PID_C, COIT_TOWER, planned_duration_min=30),
        ]
        itinerary = Itinerary(stops=stops)
        calls: list = []
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs(
                [
                    DirectionsLeg(duration_s=600, distance_m=800.0),  # 10 min
                    DirectionsLeg(duration_s=900, distance_m=1200.0),  # 15 min
                ],
                calls=calls,
            ),
        )

        result = await retime(itinerary)

        assert result.stops[0].arrival_time == START
        assert result.stops[1].arrival_time == START + timedelta(minutes=90 + 10)
        assert result.stops[2].arrival_time == START + timedelta(minutes=90 + 10 + 45 + 15)
        # All three stops were geocoded -> all three coordinates went to route_legs, in order.
        assert calls == [([FERRY_BUILDING, TRANSAMERICA, COIT_TOWER], "walk")]

    async def test_haversine_fallback_path_still_returns_coherent_itinerary(self):
        """No GOOGLE_DIRECTIONS_API_KEY is configured (conftest clears the
        get_settings cache around every test, and this repo's .env does not
        exist), so route_legs is NOT monkeypatched here: it runs for real and
        takes its own haversine-fallback path, with no network involved.
        This confirms retime's plumbing works against route_legs' actual
        fallback output, not just a fake standing in for it."""
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START, planned_duration_min=90),
            _geocoded_stop(PID_B, TRANSAMERICA, planned_duration_min=45),
        ]
        itinerary = Itinerary(stops=stops)

        result = await retime(itinerary)

        walk_s = haversine_m(FERRY_BUILDING, TRANSAMERICA) / WALKING_SPEED_M_PER_MIN * 60
        expected_delta_s = 90 * 60 + walk_s
        actual_delta_s = (result.stops[1].arrival_time - START).total_seconds()
        assert actual_delta_s == pytest.approx(expected_delta_s, abs=1.0)  # rounded to the second
        assert result.stops[0].arrival_time == START


class TestNonFatalFailures:
    """The core contract: retime never raises, and any failure means 'give
    back exactly the itinerary that came in' -- same object, not a copy."""

    async def test_route_legs_raising_is_swallowed(self, monkeypatch):
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START),
            _geocoded_stop(PID_B, TRANSAMERICA),
        ]
        itinerary = Itinerary(stops=stops)

        async def _boom(stops, mode="walk"):
            raise RuntimeError("route_legs is documented to never raise, but retime must not trust that")

        monkeypatch.setattr("app.pipeline.retime.route_legs", _boom)

        result = await retime(itinerary)

        assert result is itinerary

    async def test_too_few_legs_is_swallowed(self, monkeypatch):
        """chain_arrival_times raises ValueError when route_legs comes back
        short. Three geocoded stops need 2 legs; the fake returns 1."""
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START),
            _geocoded_stop(PID_B, TRANSAMERICA),
            _geocoded_stop(PID_C, COIT_TOWER),
        ]
        itinerary = Itinerary(stops=stops)
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs([DirectionsLeg(duration_s=300, distance_m=400.0)]),
        )

        result = await retime(itinerary)

        assert result is itinerary

    async def test_fewer_than_two_geocoded_stops_returns_unchanged(self):
        # Zero geocoded stops.
        itinerary = Itinerary(stops=[_stop(PID_A, arrival_time=START), _stop(PID_B)])
        assert await retime(itinerary) is itinerary

        # Exactly one geocoded stop -- nothing to chain a leg between.
        itinerary_one = Itinerary(
            stops=[_geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START), _stop(PID_B)]
        )
        assert await retime(itinerary_one) is itinerary_one

    async def test_first_geocoded_stop_missing_arrival_time_returns_unchanged(self):
        # Neither geocoded stop has an arrival_time to chain from.
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING),
            _geocoded_stop(PID_B, TRANSAMERICA),
        ]
        itinerary = Itinerary(stops=stops)

        result = await retime(itinerary)

        assert result is itinerary


class TestImmutabilityAndFieldPreservation:
    async def test_input_itinerary_is_not_mutated(self, monkeypatch):
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START),
            _geocoded_stop(PID_B, TRANSAMERICA),
        ]
        itinerary = Itinerary(stops=stops)
        original_arrival_times = [s.arrival_time for s in itinerary.stops]
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs([DirectionsLeg(duration_s=300, distance_m=400.0)]),
        )

        result = await retime(itinerary)

        assert result is not itinerary
        assert [s.arrival_time for s in itinerary.stops] == original_arrival_times
        assert itinerary.stops[1].arrival_time is None

    async def test_non_time_fields_survive_untouched(self, monkeypatch):
        stops = [
            _geocoded_stop(
                PID_A,
                FERRY_BUILDING,
                arrival_time=START,
                name="Ferry Building Marketplace",
                address="1 Ferry Building",
                rating=4.5,
                price_level=2,
                rationale="great oysters",
                primary_type="tourist_attraction",
                booking_url="https://example.com/book",
                booking_provider="google_maps",
                slot=0,
            ),
            _geocoded_stop(
                PID_B,
                TRANSAMERICA,
                name="Transamerica Pyramid",
                rationale="iconic skyline stop",
                primary_type="tourist_attraction",
                slot=1,
            ),
        ]
        itinerary = Itinerary(stops=stops, narrative="A walking tour of the Financial District.")
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs([DirectionsLeg(duration_s=300, distance_m=400.0)]),
        )

        result = await retime(itinerary)

        assert result.narrative == itinerary.narrative
        assert result.constraints == itinerary.constraints
        for before, after in zip(itinerary.stops, result.stops, strict=True):
            assert after.model_dump(exclude={"arrival_time"}) == before.model_dump(
                exclude={"arrival_time"}
            )


class TestMissingCoordinates:
    """Design choice: retime does NOT require every stop to have coordinates
    (v1's node did -- `len(coords) != len(stops)` was an all-or-nothing
    no-op guard). Here, stops missing lat/lng are simply skipped when
    collecting the geocoded run; they are not a wall that stops collection,
    and they come back exactly as they went in. A single ungeocoded place
    (a hydration gap, not a routing failure) should not throw away real
    routing for every OTHER stop in the itinerary.
    """

    async def test_stop_missing_coordinates_is_skipped_not_a_wall(self, monkeypatch):
        # Middle stop has no lat/lng. The other two should chain DIRECTLY
        # against each other, skipping over it.
        stops = [
            _geocoded_stop(PID_A, FERRY_BUILDING, arrival_time=START, planned_duration_min=60),
            _stop(PID_B, planned_duration_min=45),  # no coordinates
            _geocoded_stop(PID_C, COIT_TOWER, planned_duration_min=30),
        ]
        itinerary = Itinerary(stops=stops)
        calls: list = []
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs([DirectionsLeg(duration_s=600, distance_m=800.0)], calls=calls),  # 10 min
        )

        result = await retime(itinerary)

        # Only the two geocoded points were sent to route_legs.
        assert calls == [([FERRY_BUILDING, COIT_TOWER], "walk")]
        # The ungeocoded middle stop is untouched -- same (missing) arrival_time.
        assert result.stops[1].arrival_time is None
        assert result.stops[1].model_dump() == stops[1].model_dump()
        assert result.stops[0].arrival_time == START
        # C = A's 60 min dwell + B's 45 min dwell + the 10 min A->C walk.
        #
        # B is skipped for ROUTING because it has no coordinates, but the user
        # still spends 45 minutes there. An earlier version chained the
        # geocoded stops directly and asserted 60 + 10, which put C at 19:10 --
        # 45 minutes before the visitor has finished at B. Skipping a stop we
        # cannot route through must not mean pretending it takes no time.
        assert result.stops[2].arrival_time == START + timedelta(minutes=60 + 45 + 10)

    async def test_first_stop_missing_coordinates_uses_first_geocoded_stop_as_anchor(
        self, monkeypatch
    ):
        # itinerary.stops[0] has no coordinates; the first GEOCODED stop
        # (index 1) is what anchors the chain, per its own arrival_time.
        stops = [
            _stop(PID_A, planned_duration_min=20),  # no coordinates, not the anchor
            _geocoded_stop(
                PID_B, FERRY_BUILDING, arrival_time=START, planned_duration_min=60
            ),
            _geocoded_stop(PID_C, COIT_TOWER, planned_duration_min=30),
        ]
        itinerary = Itinerary(stops=stops)
        monkeypatch.setattr(
            "app.pipeline.retime.route_legs",
            _fake_route_legs([DirectionsLeg(duration_s=600, distance_m=800.0)]),  # 10 min
        )

        result = await retime(itinerary)

        assert result.stops[0].arrival_time is None
        assert result.stops[1].arrival_time == START
        assert result.stops[2].arrival_time == START + timedelta(minutes=60 + 10)
