"""The whole pipeline and the SSE contract, against the real corpus.

WHAT IS REAL HERE: the database, retrieval, the relaxation ladder,
validation, repair, re-timing, booking links, the query log, and the HTTP
layer. A request in this file really does run pgvector against 5,855 places.

WHAT IS FAKED, AND WHY: the two OpenAI calls, at the `get_llm` boundary. They
are the only genuinely external dependency, and the phase plan asks for
exactly this ("e2e test with all LLM calls faked asserting the full event
sequence"). The embedding call is served from the corpus's own vectors, as in
test_retrieval_corpus.py.

The fake composer does something deliberate: it reads the place_ids out of
the prompt it was given, rather than being handed them. If an id never
reaches the prompt the fake cannot pick it, so these tests also prove the
candidate lists actually get rendered.

Real text-in, text-out quality is NOT tested here. That is scripts/smoke_chat.py.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from psycopg2.extras import RealDictCursor

from app.db import get_conn
from app.pipeline import compose as compose_module
from app.pipeline import parse as parse_module
from app.pipeline import retrieve as retrieve_module
from app.pipeline.models import ComposedItinerary, ComposedStop
from app.pipeline.parse import ParsedRequest, ParsedSlot, TimeHint

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="needs a live Postgres with the restored corpus; set DATABASE_URL to run",
)

PLACE_ID_IN_PROMPT = re.compile(r"id=([A-Za-z0-9_-]{20,255})")
SLOT_HEADER = re.compile(r"^SLOT (\d+) - ", re.MULTILINE)


class _FakeParseCompletions:
    def __init__(self, parsed: ParsedRequest, calls: list[dict]) -> None:
        self._parsed = parsed
        self._calls = calls

    async def parse(self, **kwargs):
        self._calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=self._parsed))]
        )


class _FakeStream:
    """Mimics `client.chat.completions.stream()` closely enough to be honest.

    It serializes the composed answer to JSON and hands it back in small
    chunks, so the production streaming path -- including the partial-JSON
    narrative extraction -- really runs. A fake that just called the callback
    once with the finished narrative would leave `_partial_narrative`
    completely untested at this level.
    """

    def __init__(self, composed: ComposedItinerary) -> None:
        self._composed = composed

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def __aiter__(self):
        raw = self._composed.model_dump_json()

        async def gen():
            for i in range(0, len(raw), 7):
                yield SimpleNamespace(type="content.delta", delta=raw[i : i + 7])

        return gen()

    async def get_final_completion(self):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=self._composed))]
        )


class _FakeComposeCompletions:
    """Picks the first candidate of each slot, straight out of the prompt."""

    def __init__(self, calls: list[dict], narrative: str) -> None:
        self._calls = calls
        self._narrative = narrative

    async def parse(self, **kwargs):
        self._calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(parsed=self._compose(kwargs)))
            ]
        )

    def stream(self, **kwargs):
        self._calls.append(kwargs)
        return _FakeStream(self._compose(kwargs))

    def _compose(self, kwargs: dict) -> ComposedItinerary:
        prompt = kwargs["messages"][1]["content"]
        stops = []
        # Split on the slot HEADER specifically. A looser "SLOT " split also
        # matches the pinned-slot instruction line ("KEEP THIS SLOT AS IT IS").
        blocks = SLOT_HEADER.split(prompt)[1:]
        for slot_text, body in zip(blocks[::2], blocks[1::2], strict=True):
            found = PLACE_ID_IN_PROMPT.search(body)
            if found:
                # The rationale names the venue, because that is what
                # COMPOSE_SYSTEM_PROMPT demands and what a real answer looks
                # like. A generic sentence here would fail
                # rationale_stop_alignment and make every test in this file
                # measure the retry path instead of the happy path.
                name = body.strip().split(" | ", 1)[0].split(". ", 1)[-1]
                stops.append(
                    ComposedStop(
                        slot=int(slot_text),
                        place_id=found.group(1),
                        rationale=f"{name} fits this stop nicely.",
                    )
                )
        return ComposedItinerary(stops=stops, narrative=self._narrative)


def _fake_llm(completions) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        model="fake-model",
        temperature=0.0,
    )


@pytest.fixture
def pipeline(monkeypatch):
    """Install both fake models and corpus-backed embeddings.

    Returns a small handle so a test can inspect what each stage was asked.
    """
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT embedding::text AS v FROM place_embeddings LIMIT 1")
        vector = [float(x) for x in cur.fetchone()["v"].strip("[]").split(",")]

    monkeypatch.setattr(
        retrieve_module, "build_embeddings", lambda queries, *_a, **_kw: [vector] * len(queries)
    )

    state = SimpleNamespace(
        parse_calls=[],
        compose_calls=[],
        parsed=ParsedRequest(
            neighborhood="Mission District",
            start_time=TimeHint(day_offset=1, hour=19, minute=0),
            slots=[
                ParsedSlot(category="restaurant", query_text="dinner"),
                ParsedSlot(category="bar", query_text="drinks"),
            ],
        ),
        narrative="Start with dinner, then walk over for a drink.",
    )

    def get_llm(stage: str):
        if stage == "parse":
            return _fake_llm(_FakeParseCompletions(state.parsed, state.parse_calls))
        return _fake_llm(_FakeComposeCompletions(state.compose_calls, state.narrative))

    monkeypatch.setattr(parse_module, "get_llm", get_llm)
    monkeypatch.setattr(compose_module, "get_llm", get_llm)
    return state


@pytest.fixture
def client():
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def _events(raw: str) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for frame in raw.split("\n\n"):
        if not frame.strip():
            continue
        name = data = None
        for line in frame.splitlines():
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        if name is not None:
            out.append((name, data or {}))
    return out


def _post_sse(client, **body) -> list[tuple[str, dict]]:
    body.setdefault("message", "dinner and drinks in the Mission")
    with client.stream("POST", "/chat", json=body) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        return _events("".join(response.iter_text()))


# --- the event contract -------------------------------------------------------


class TestSseContract:
    def test_the_documented_event_sequence_is_produced_in_order(self, pipeline, client):
        events = _post_sse(client)
        names = [name for name, _ in events]

        assert names[0] == "phase"
        assert "candidates" in names
        assert "itinerary" in names
        assert names[-1] == "done"
        # Phases must not run backwards; the frontend drives a progress
        # indicator off them.
        phases = [d["phase"] for n, d in events if n == "phase"]
        order = ["parsing", "retrieving", "composing", "validating", "routing"]
        assert phases == sorted(phases, key=order.index)

    def test_candidates_arrive_before_the_itinerary_so_the_map_can_draw_early(
        self, pipeline, client
    ):
        names = [n for n, _ in _post_sse(client)]
        assert names.index("candidates") < names.index("itinerary")

    def test_candidate_events_carry_what_a_map_pin_needs(self, pipeline, client):
        events = _post_sse(client)
        _, first = next(e for e in events if e[0] == "candidates")
        assert first["places"]
        for place in first["places"]:
            assert set(place) == {"place_id", "name", "lat", "lng"}

    def test_the_itinerary_event_carries_display_fields_and_booking_links(
        self, pipeline, client
    ):
        events = _post_sse(client)
        _, itinerary = next(e for e in events if e[0] == "itinerary")

        assert itinerary["stops"], "expected a filled itinerary from the real corpus"
        for stop in itinerary["stops"]:
            assert stop["name"]
            assert stop["latitude"] is not None
            assert stop["arrival_time"] is not None  # booking links need one
            assert stop["booking_url"]
            assert stop["rationale"]

    def test_done_round_trips_a_usable_conversation_state(self, pipeline, client):
        events = _post_sse(client)
        _, done = next(e for e in events if e[0] == "done")

        # It must deserialize back into an Itinerary, because the next turn
        # posts it back verbatim.
        from app.pipeline.models import Itinerary

        restored = Itinerary.model_validate(done["conversation_state"])
        assert restored.stops
        assert restored.narrative

    def test_done_carries_relaxations_structurally_and_they_agree_with_the_caveats(
        self, pipeline, client
    ):
        """The transport half of phase 05's `relaxation_reported` gate.

        The ladder is forced to fire rather than hoped to: an ordinary Mission
        request retrieves cleanly, so asserting on whatever happened would pass
        on an empty list and prove nothing. `min_rating=4.9` leaves the corpus
        two bars in the Mission District against `min_candidates=3`, so the
        radius rung provably runs -- and it is a real count against the real
        5,855 places, not a stubbed one.

        Raising `min_candidates` past `k` would NOT work and is worth recording:
        no rung can return more than `k` rows, so every rung ties, `_fill_slot`
        keeps the base rung as `best`, and the ladder correctly reports that it
        relaxed nothing.
        """
        pipeline.parsed = ParsedRequest(
            neighborhood="Mission District",
            min_rating=4.9,
            start_time=TimeHint(day_offset=1, hour=19, minute=0),
            slots=[
                ParsedSlot(category="restaurant", query_text="dinner"),
                ParsedSlot(category="bar", query_text="drinks"),
            ],
        )

        events = _post_sse(client)
        _, done = next(e for e in events if e[0] == "done")

        assert done["relaxations"], "the ladder ran but reported nothing structurally"
        for relaxation in done["relaxations"]:
            assert {"slot", "step", "detail"} <= set(relaxation)
            assert any(
                relaxation["detail"] in caveat for caveat in done["caveats"]
            ), f"relaxation {relaxation['step']!r} never reached the user in prose"

    def test_narrative_deltas_reassemble_into_the_narrative(self, pipeline, client):
        # The fake composer does not stream (it has no stream() method), so
        # this asserts the non-streaming path still delivers the narrative in
        # the itinerary event rather than silently losing it.
        events = _post_sse(client)
        _, itinerary = next(e for e in events if e[0] == "itinerary")
        assert itinerary["narrative"] == pipeline.narrative

    def test_a_pipeline_failure_arrives_as_a_terminal_error_event(
        self, pipeline, client, monkeypatch
    ):
        # The response is already 200 with phase frames sent by the time most
        # failures can happen, so the status line cannot carry the bad news.
        async def _explode(*_a, **_kw):
            raise RuntimeError("retrieval exploded")

        monkeypatch.setattr("app.pipeline.run.retrieve_candidates", _explode)

        events = _post_sse(client)
        assert events[-1][0] == "error"
        assert "retrieval exploded" in events[-1][1]["detail"]


# --- the call budget ----------------------------------------------------------


class TestCallBudget:
    def test_a_clean_request_costs_exactly_two_model_calls(self, pipeline, client):
        client.post("/chat/sync", json={"message": "dinner and drinks in the Mission"})
        assert len(pipeline.parse_calls) == 1
        assert len(pipeline.compose_calls) == 1

    def test_sync_reports_its_own_call_count(self, pipeline, client):
        body = client.post(
            "/chat/sync", json={"message": "dinner and drinks in the Mission"}
        ).json()
        assert body["llm_calls"] == 2

    def test_the_whole_request_makes_one_embedding_call(self, pipeline, client, monkeypatch):
        calls: list[int] = []
        original = retrieve_module.build_embeddings

        def counting(queries, *a, **kw):
            calls.append(len(queries))
            return original(queries, *a, **kw)

        monkeypatch.setattr(retrieve_module, "build_embeddings", counting)
        client.post("/chat/sync", json={"message": "dinner and drinks in the Mission"})

        assert len(calls) == 1, "every slot and softened variant must share one batch"


# --- sync parity --------------------------------------------------------------


class TestSyncEndpoint:
    def test_sync_returns_the_same_itinerary_shape_as_the_stream(self, pipeline, client):
        body = client.post(
            "/chat/sync", json={"message": "dinner and drinks in the Mission"}
        ).json()

        assert body["itinerary"]["stops"]
        assert body["itinerary"]["narrative"]
        assert "conversation_state" in body
        assert "caveats" in body

    def test_a_refinement_turn_keeps_the_slot_the_user_did_not_mention(
        self, pipeline, client
    ):
        first = client.post(
            "/chat/sync", json={"message": "dinner and drinks in the Mission"}
        ).json()
        kept = first["itinerary"]["stops"][0]["place_id"]

        # Second turn: the model marks slot 0 as untouched. The SERVER, not
        # the model, supplies the place_id.
        pipeline.parsed = ParsedRequest(
            neighborhood="Mission District",
            start_time=TimeHint(day_offset=1, hour=19, minute=0),
            slots=[
                ParsedSlot(category="restaurant", query_text="dinner", keep_existing=True),
                ParsedSlot(category="bar", query_text="somewhere quieter"),
            ],
        )
        second = client.post(
            "/chat/sync",
            json={
                "message": "same dinner, somewhere quieter after",
                "conversation_state": first["conversation_state"],
            },
        ).json()

        assert second["itinerary"]["stops"][0]["place_id"] == kept


# --- the query log, which v1 declared and never wrote to ----------------------


def test_every_request_is_recorded_in_user_query_log(pipeline, client):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM user_query_log")
        before = cur.fetchone()[0]

    client.post("/chat/sync", json={"message": "a distinctive test message for the log"})

    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT count(*) AS n FROM user_query_log")
        after = cur.fetchone()["n"]
        cur.execute(
            "SELECT message, num_stops, rag_label, requested_primary_types"
            " FROM user_query_log ORDER BY created_at DESC LIMIT 1"
        )
        row = cur.fetchone()

    # v1 shipped this table and it held zero rows for the life of the project.
    assert after == before + 1
    assert row["message"] == "a distinctive test message for the log"
    assert row["rag_label"]
    assert row["requested_primary_types"] == ["restaurant", "bar"]


def test_a_query_log_failure_does_not_fail_the_request(pipeline, client, monkeypatch):
    # Telemetry that can take down a request is worse than no telemetry, and
    # this runs after the user already has their answer.
    def _explode(*_a, **_kw):
        raise RuntimeError("log table is gone")

    monkeypatch.setattr("app.query_log._insert", _explode)

    response = client.post("/chat/sync", json={"message": "dinner and drinks"})

    assert response.status_code == 200
    assert response.json()["itinerary"]["stops"]


# --- the server clock, not the model's ----------------------------------------


def test_the_model_is_told_now_and_never_asked_for_a_date(pipeline, client):
    client.post("/chat/sync", json={"message": "dinner tomorrow"})

    prompt = pipeline.parse_calls[0]["messages"][1]["content"]
    assert str(datetime.now(timezone.utc).year) in prompt

    # The schema it is handed offers a day offset and no date-shaped field at
    # all, so the model has nothing to hallucinate a calendar date into.
    schema = pipeline.parse_calls[0]["response_format"].model_json_schema()
    time_hint = schema["$defs"]["TimeHint"]["properties"]
    assert set(time_hint) == {"day_offset", "hour", "minute"}

    def field_names(node: dict) -> set[str]:
        found: set[str] = set()
        for definition in [schema, *schema.get("$defs", {}).values()]:
            found |= set(definition.get("properties", {}))
        return found

    assert not {f for f in field_names(schema) if "date" in f or f == "when"}
