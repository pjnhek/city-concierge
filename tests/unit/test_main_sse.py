"""The `/chat` SSE wire contract.

Nothing tested this before phase 06, because nothing consumed it. The frontend
now does, and the parts it depends on are exactly the parts a Python test of
`run_pipeline` cannot see: the event NAMES, their ORDER, and the JSON shape of
each frame. A pipeline change that keeps every stage correct and quietly
renames `narrative_replaced` would pass the other 620 tests and break the
client silently.

`run_pipeline` is mocked here on purpose and this stays a unit test: the
subject is the transport, not the pipeline. `tests/e2e/` covers the real thing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import main
from app.pipeline.models import (
    Itinerary,
    PlanSpec,
    Relaxation,
    Stop,
    UserConstraints,
)
from app.pipeline.run import PipelineResult

VALID_PID = "ChIJk1Ll3xGAhYARC8CG9K6JHlA"
OTHER_PID = "ChIJ3zGpF5R_j4ARoJ8mS0Kh2vQ"


def _stop(slot: int, place_id: str, name: str) -> Stop:
    return Stop(
        slot=slot,
        place_id=place_id,
        name=name,
        rationale="because",
        source="google_places",
        latitude=37.7,
        longitude=-122.4,
        arrival_time=datetime(2026, 8, 12, 19, 0, tzinfo=timezone.utc),
        types=["restaurant", "thai_restaurant"],
    )


def _result(**overrides) -> PipelineResult:
    defaults = {
        "itinerary": Itinerary(
            constraints=UserConstraints(),
            stops=[_stop(0, VALID_PID, "Kin Khao"), _stop(2, OTHER_PID, "Trick Dog")],
            narrative="Dinner then a drink.",
        ),
        "spec": PlanSpec(
            start_time=datetime(2026, 8, 12, 19, 0, tzinfo=timezone.utc),
            constraints=UserConstraints(),
        ),
        "caveats": ["Widened past the Mission.", "I could only fill 2 of the 3 stops."],
        "violations": ["temporal_coherence"],
        "relaxations": [Relaxation(slot=2, step="radius", detail="widened to ~1.2km")],
    }
    return PipelineResult(**{**defaults, **overrides})


def _frames(text: str) -> list[tuple[str, dict]]:
    """Parse the raw SSE body into (event, payload) pairs."""
    out: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        event = ""
        data = ""
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = line[len("data: ") :]
        if data:
            out.append((event, json.loads(data)))
    return out


@pytest.fixture
def client(monkeypatch):
    """A client whose pipeline emits a realistic progress sequence, then returns."""

    async def fake_run_pipeline(message, prior, now, emit=None, **_):
        if emit is not None:
            await emit("phase", {"phase": "parsing"})
            await emit("phase", {"phase": "retrieving"})
            await emit(
                "candidates",
                {
                    "slot": 0,
                    "places": [{"place_id": VALID_PID, "name": "Kin Khao", "lat": 37.7, "lng": -122.4}],
                },
            )
            await emit("phase", {"phase": "composing"})
            await emit("delta", {"text": "Dinner then "})
            await emit("delta", {"text": "dessert."})
            await emit("phase", {"phase": "routing"})
        return _result(narrative_superseded=True)

    async def no_log(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(main, "log_query", no_log)
    with TestClient(main.app) as test_client:
        yield test_client


def _post(client) -> list[tuple[str, dict]]:
    response = client.post("/chat", json={"message": "dinner then a drink"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return _frames(response.text)


class TestChatSseContract:
    def test_event_names_and_order(self, client):
        assert [name for name, _ in _post(client)] == [
            "phase",
            "phase",
            "candidates",
            "phase",
            "delta",
            "delta",
            "phase",
            "narrative_replaced",
            "itinerary",
            "done",
        ]

    def test_candidates_precede_the_composer(self, client):
        names = [name for name, _ in _post(client)]
        # The whole reason the first frame lands in ~0.2s: the map can draw
        # before a word of prose exists. If `candidates` ever moves after
        # `delta`, the perceived-latency story is gone and nothing else fails.
        assert names.index("candidates") < names.index("delta")

    def test_narrative_replaced_precedes_the_itinerary(self, client):
        names = [name for name, _ in _post(client)]
        assert names.index("narrative_replaced") < names.index("itinerary")

    def test_itinerary_stops_carry_their_slot(self, client):
        payload = dict(_post(client))["itinerary"]
        # Not positions. Slot 1 was dropped, so index 1 holds slot 2, and a
        # client joining `relaxations[].slot` on position would attribute this
        # turn's widening to the wrong stop.
        assert [stop["slot"] for stop in payload["stops"]] == [0, 2]

    def test_itinerary_stop_shape(self, client):
        stop = dict(_post(client))["itinerary"]["stops"][0]
        assert set(stop) == {
            "slot",
            "place_id",
            "name",
            "address",
            "rating",
            "price_level",
            "primary_type",
            "latitude",
            "longitude",
            "arrival_time",
            "rationale",
            "booking_url",
            "booking_provider",
        }

    def test_arrival_time_keeps_its_utc_offset(self, client):
        stop = dict(_post(client))["itinerary"]["stops"][0]
        # A naive datetime here is what used to 500 the server on the next
        # refinement turn. The client round-trips this string verbatim.
        assert stop["arrival_time"].endswith("Z") or "+" in stop["arrival_time"][10:]

    def test_done_carries_all_four_keys(self, client):
        payload = dict(_post(client))["done"]
        assert set(payload) == {
            "conversation_state",
            "caveats",
            "unresolved_checks",
            "relaxations",
        }
        assert payload["caveats"] == [
            "Widened past the Mission.",
            "I could only fill 2 of the 3 stops.",
        ]
        assert payload["unresolved_checks"] == ["temporal_coherence"]
        assert payload["relaxations"] == [
            {"slot": 2, "step": "radius", "detail": "widened to ~1.2km"}
        ]

    def test_conversation_state_round_trips_as_a_full_itinerary(self, client):
        state = dict(_post(client))["done"]["conversation_state"]
        # The server reads stops[].arrival_time off whatever comes back, so
        # this has to be the whole itinerary, not a stop summary.
        assert set(state) == {"constraints", "stops", "narrative"}
        assert state["stops"][0]["slot"] == 0

    def test_a_pipeline_failure_arrives_in_band_with_a_200(self, monkeypatch):
        async def boom(*_args, **_kwargs):
            raise RuntimeError("connection to server at 127.0.0.1 failed")

        async def no_log(*_args, **_kwargs):
            return None

        monkeypatch.setattr(main, "run_pipeline", boom)
        monkeypatch.setattr(main, "log_query", no_log)
        with TestClient(main.app) as test_client:
            response = test_client.post("/chat", json={"message": "x"})

        # 200, because by the time this can happen the status line is long
        # gone. A client that only checks res.ok would see success and hang.
        assert response.status_code == 200
        assert _frames(response.text) == [
            ("error", {"detail": "connection to server at 127.0.0.1 failed"})
        ]

    def test_no_narrative_replaced_when_the_prose_still_matches(self, monkeypatch):
        async def fake(message, prior, now, emit=None, **_):
            if emit is not None:
                await emit("delta", {"text": "Dinner then a drink."})
            return _result(narrative_superseded=False)

        async def no_log(*_args, **_kwargs):
            return None

        monkeypatch.setattr(main, "run_pipeline", fake)
        monkeypatch.setattr(main, "log_query", no_log)
        with TestClient(main.app) as test_client:
            names = [name for name, _ in _frames(test_client.post("/chat", json={"message": "x"}).text)]

        assert "narrative_replaced" not in names


class TestChatSyncShape:
    """The eval harness's door. Same payload builders, so it moves with /chat."""

    def test_sync_response_carries_slots_and_relaxations(self, monkeypatch):
        async def fake(*_args, **_kwargs):
            return _result()

        async def no_log(*_args, **_kwargs):
            return None

        monkeypatch.setattr(main, "run_pipeline", fake)
        monkeypatch.setattr(main, "log_query", no_log)
        with TestClient(main.app) as test_client:
            body = test_client.post("/chat/sync", json={"message": "x"}).json()

        assert [stop["slot"] for stop in body["itinerary"]["stops"]] == [0, 2]
        assert body["relaxations"] == [{"slot": 2, "step": "radius", "detail": "widened to ~1.2km"}]
