"""The composer, and the gate that treats its output as a proposal.

The load-bearing tests here are the ones that VERIFY candidates-only
selection rather than assuming it. The prompt asks the model to copy a
place_id from the list; these tests assert what happens when it does not,
because that is the case the prompt cannot control.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.pipeline import compose as compose_module
from app.pipeline.compose import (
    _partial_narrative,
    compose_itinerary,
    hydrate,
    offered_candidate,
    propose_itinerary,
)
from app.pipeline.models import (
    Candidate,
    ComposedItinerary,
    ComposedStop,
    PlanSpec,
    SlotSpec,
    UserConstraints,
)

PID_A = "ChIJaaaaaaaaaaaaaaaaaaaaaa"
PID_B = "ChIJbbbbbbbbbbbbbbbbbbbbbb"
PID_C = "ChIJcccccccccccccccccccccc"
GHOST = "ChIJghostghostghostghostgh"

NOW = datetime(2026, 8, 5, 19, 0, tzinfo=timezone.utc)


def _candidate(place_id: str, name: str = "Somewhere", **kw: Any) -> Candidate:
    base: dict[str, Any] = {
        "place_id": place_id,
        "name": name,
        "primary_type": "Cocktail Bar",
        "rating": 4.4,
        "price_level": 2,
        "lat": 37.78,
        "lng": -122.41,
        "source": "google_places",
        "open_at_target": True,
    }
    return Candidate(**{**base, **kw})


def _spec(n: int = 2) -> PlanSpec:
    return PlanSpec(
        start_time=NOW,
        constraints=UserConstraints(neighborhood="Mission District"),
        slots=[
            SlotSpec(index=i, category="bar", query_text="drinks") for i in range(n)
        ],
    )


# --- hydration: the gate ------------------------------------------------------


class TestHydrate:
    def test_a_valid_pick_becomes_a_full_stop(self):
        composed = ComposedItinerary(
            stops=[ComposedStop(slot=0, place_id=PID_A, rationale="Great negronis.")],
            narrative="A good evening.",
        )
        candidates = {0: [_candidate(PID_A, "Trick Dog")]}

        itinerary = hydrate(composed, _spec(1), candidates)

        stop = itinerary.stops[0]
        assert stop.place_id == PID_A
        assert stop.name == "Trick Dog"  # from the candidate, not the model
        assert stop.rating == 4.4
        assert stop.latitude == 37.78
        assert stop.rationale == "Great negronis."  # the one thing the model owns
        assert itinerary.narrative == "A good evening."

    def test_a_place_id_that_was_never_offered_is_dropped(self):
        # The whole reason the composer's output is a proposal. There is no
        # candidate behind an unoffered id, so every field of the Stop would
        # have to be invented.
        composed = ComposedItinerary(
            stops=[
                ComposedStop(slot=0, place_id=PID_A, rationale="ok"),
                ComposedStop(slot=1, place_id=GHOST, rationale="a place I know"),
            ],
            narrative="...",
        )
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}

        itinerary = hydrate(composed, _spec(), candidates)

        assert [s.place_id for s in itinerary.stops] == [PID_A]

    def test_a_place_offered_for_a_different_slot_is_dropped(self):
        # Hydration is per slot: the model may only pick from THIS slot's
        # list. (validate's hallucination check is deliberately looser, asking
        # only whether the id was offered anywhere, so the two do different
        # jobs and a wrong-slot pick is caught here.)
        composed = ComposedItinerary(
            stops=[ComposedStop(slot=1, place_id=PID_A, rationale="ok")],
            narrative="...",
        )
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}

        itinerary = hydrate(composed, _spec(), candidates)

        assert itinerary.stops == []

    def test_stops_come_back_in_slot_order_however_the_model_emitted_them(self):
        composed = ComposedItinerary(
            stops=[
                ComposedStop(slot=1, place_id=PID_B, rationale="second"),
                ComposedStop(slot=0, place_id=PID_A, rationale="first"),
            ],
            narrative="...",
        )
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}

        itinerary = hydrate(composed, _spec(), candidates)

        assert [s.slot for s in itinerary.stops] == [0, 1]

    def test_a_repeated_slot_keeps_the_first_pick(self):
        # A second stop for the same slot is not a choice the model was
        # offered, and silently keeping the last one would make the result
        # depend on emission order.
        composed = ComposedItinerary(
            stops=[
                ComposedStop(slot=0, place_id=PID_A, rationale="first"),
                ComposedStop(slot=0, place_id=PID_B, rationale="second"),
            ],
            narrative="...",
        )
        candidates = {0: [_candidate(PID_A), _candidate(PID_B)]}

        itinerary = hydrate(composed, _spec(1), candidates)

        assert [s.place_id for s in itinerary.stops] == [PID_A]

    def test_constraints_come_from_the_spec_not_the_model(self):
        composed = ComposedItinerary(stops=[], narrative="...")
        itinerary = hydrate(composed, _spec(), {})
        assert itinerary.constraints.neighborhood == "Mission District"

    def test_an_empty_composition_is_an_empty_itinerary_not_an_error(self):
        # The honest-failure path: no viable stops means no stops.
        itinerary = hydrate(ComposedItinerary(stops=[], narrative="Sorry."), _spec(), {})
        assert itinerary.stops == []
        assert itinerary.narrative == "Sorry."


# --- the call ------------------------------------------------------------------


class _FakeCompletions:
    def __init__(self, composed: ComposedItinerary | None, calls: list[dict]) -> None:
        self._composed = composed
        self._calls = calls

    async def parse(self, **kwargs):
        self._calls.append(kwargs)
        message = SimpleNamespace(parsed=self._composed)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeLLM:
    def __init__(self, composed: ComposedItinerary | None) -> None:
        self.calls: list[dict] = []
        completions = _FakeCompletions(composed, self.calls)
        self.client = SimpleNamespace(
            chat=SimpleNamespace(completions=completions)
        )
        self.model = "gpt-4o-mini"
        self.temperature = 0.5


@pytest.fixture
def fake_llm(monkeypatch):
    def _install(composed: ComposedItinerary | None) -> _FakeLLM:
        llm = _FakeLLM(composed)
        monkeypatch.setattr(compose_module, "get_llm", lambda _stage: llm)
        return llm

    return _install


class TestComposeItinerary:
    async def test_returns_a_hydrated_itinerary(self, fake_llm):
        fake_llm(
            ComposedItinerary(
                stops=[ComposedStop(slot=0, place_id=PID_A, rationale="ok")],
                narrative="Off you go.",
            )
        )
        candidates = {0: [_candidate(PID_A, "Trick Dog")]}

        itinerary = await compose_itinerary("drinks", _spec(1), candidates)

        assert itinerary.stops[0].name == "Trick Dog"
        assert itinerary.narrative == "Off you go."

    async def test_makes_exactly_one_model_call(self, fake_llm):
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        await compose_itinerary("drinks", _spec(1), {0: [_candidate(PID_A)]})
        assert len(llm.calls) == 1

    async def test_uses_the_configured_model_and_temperature(self, fake_llm):
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        await compose_itinerary("drinks", _spec(1), {0: [_candidate(PID_A)]})
        assert llm.calls[0]["model"] == "gpt-4o-mini"
        assert llm.calls[0]["temperature"] == 0.5
        assert llm.calls[0]["response_format"] is ComposedItinerary

    async def test_the_prompt_contains_every_candidate_id(self, fake_llm):
        # If an id never reaches the prompt the model cannot pick it, and the
        # candidate might as well not have been retrieved.
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        candidates = {0: [_candidate(PID_A), _candidate(PID_B)], 1: [_candidate(PID_C)]}

        await compose_itinerary("drinks", _spec(), candidates)

        prompt = llm.calls[0]["messages"][1]["content"]
        for pid in (PID_A, PID_B, PID_C):
            assert pid in prompt

    async def test_relaxations_reach_the_prompt(self, fake_llm):
        # The composer has to be able to mention them, or the narrative
        # presents a compromise as if it were what was asked for.
        from app.pipeline.models import Relaxation

        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        relaxation = Relaxation(slot=0, step="radius", detail="looked beyond the Mission")

        await compose_itinerary(
            "drinks", _spec(1), {0: [_candidate(PID_A)]}, relaxations=[relaxation]
        )

        assert "looked beyond the Mission" in llm.calls[0]["messages"][1]["content"]

    async def test_unfilled_slots_reach_the_prompt(self, fake_llm):
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        await compose_itinerary(
            "drinks", _spec(), {0: [_candidate(PID_A)]}, unfilled_slots=[1]
        )
        assert "[1]" in llm.calls[0]["messages"][1]["content"]

    async def test_extra_instructions_are_appended_for_the_bounded_retry(self, fake_llm):
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        await compose_itinerary(
            "drinks",
            _spec(1),
            {0: [_candidate(PID_A)]},
            extra_instructions="Slot 0 was closed. Pick another.",
        )
        assert "Slot 0 was closed" in llm.calls[0]["messages"][1]["content"]

    async def test_a_refusal_raises_rather_than_returning_an_empty_itinerary(self, fake_llm):
        # An empty itinerary and a refused request look identical downstream;
        # only one of them should be shown to a user as a plan.
        fake_llm(None)
        with pytest.raises(ValueError, match="no itinerary"):
            await compose_itinerary("drinks", _spec(1), {0: [_candidate(PID_A)]})


# --- the proposal seam --------------------------------------------------------


class TestProposeItinerary:
    """The seam that exists so the MODEL can be scored, not just the result.

    `hydrate` removes an unoffered place_id before anything downstream sees it,
    which is right for the request path and useless for measurement: an eval
    that reads the hydrated itinerary can only ever report "no hallucinations",
    because the evidence was deleted on the way out. These tests pin the
    difference, since that difference is the entire reason the function exists.
    """

    async def test_an_unoffered_pick_survives_here_and_is_gone_after_hydration(
        self, fake_llm
    ):
        composed_by_model = ComposedItinerary(
            stops=[
                ComposedStop(slot=0, place_id=PID_A, rationale="ok"),
                ComposedStop(slot=1, place_id=GHOST, rationale="a bar I remember"),
            ],
            narrative="...",
        )
        fake_llm(composed_by_model)
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}

        proposal = await propose_itinerary("drinks", _spec(), candidates)
        assert proposal is not None
        # The evidence the eval needs: the model really did name a place it was
        # never given.
        assert [s.place_id for s in proposal.stops] == [PID_A, GHOST]

        fake_llm(composed_by_model)
        itinerary = await compose_itinerary("drinks", _spec(), candidates)
        assert [s.place_id for s in itinerary.stops] == [PID_A]

    async def test_a_refusal_comes_back_as_none_rather_than_raising(self, fake_llm):
        # The raise belongs to `compose_itinerary`, which owes its caller an
        # itinerary. This one owes its caller the model's answer, and "the
        # model refused" is an answer an eval has to be able to record.
        fake_llm(None)
        assert await propose_itinerary("drinks", _spec(1), {0: [_candidate(PID_A)]}) is None

    async def test_it_makes_exactly_one_model_call(self, fake_llm):
        llm = fake_llm(ComposedItinerary(stops=[], narrative="x"))
        await propose_itinerary("drinks", _spec(1), {0: [_candidate(PID_A)]})
        assert len(llm.calls) == 1


class TestOfferedCandidate:
    """One rule for 'was this pick on the menu', shared by hydration and evals."""

    def test_a_pick_from_this_slots_list_resolves_to_its_candidate(self):
        choice = ComposedStop(slot=0, place_id=PID_A, rationale="ok")
        found = offered_candidate(choice, {0: [_candidate(PID_A, "Trick Dog")]})
        assert found is not None and found.name == "Trick Dog"

    def test_a_pick_offered_only_for_another_slot_is_not_offered_here(self):
        # The per-slot rule, stated directly rather than inferred from what
        # hydrate happened to drop.
        choice = ComposedStop(slot=1, place_id=PID_A, rationale="ok")
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        assert offered_candidate(choice, candidates) is None

    def test_a_slot_with_no_candidate_list_offers_nothing(self):
        choice = ComposedStop(slot=3, place_id=PID_A, rationale="ok")
        assert offered_candidate(choice, {0: [_candidate(PID_A)]}) is None


# --- narrative streaming ------------------------------------------------------


class TestPartialNarrative:
    """Deltas arrive as fragments of a JSON document, not as prose.

    Forwarding them raw would send `\\n` and half-finished escape sequences to
    the browser, so only the unambiguously-complete prefix is released.
    """

    def test_returns_none_before_the_field_appears(self):
        assert _partial_narrative('{"stops": [') is None

    def test_reads_a_partial_string(self):
        assert _partial_narrative('{"narrative": "Start with ta') == "Start with ta"

    def test_reads_a_complete_string(self):
        assert _partial_narrative('{"narrative": "All done."}') == "All done."

    def test_decodes_escapes_rather_than_leaking_them(self):
        assert _partial_narrative('{"narrative": "line\\none"') == "line\none"

    def test_holds_back_an_incomplete_escape(self):
        # A trailing backslash may still become \n, \" or \uXXXX.
        assert _partial_narrative('{"narrative": "wait\\') == "wait"

    def test_holds_back_an_incomplete_unicode_escape(self):
        assert _partial_narrative('{"narrative": "caf\\u00') == "caf"

    def test_decodes_a_complete_unicode_escape(self):
        assert _partial_narrative('{"narrative": "caf\\u00e9"') == "café"

    def test_a_quote_inside_the_narrative_does_not_truncate_it(self):
        assert _partial_narrative('{"narrative": "the \\"best\\" bar"') == 'the "best" bar'

    def test_growing_input_never_retracts_what_it_already_returned(self):
        # The streaming contract: text already sent to the browser cannot be
        # unsent, so the prefix must only ever grow.
        full = '{"stops": [], "narrative": "Start here, then walk \\u00e9ast."}'
        previous = ""
        for i in range(len(full) + 1):
            current = _partial_narrative(full[:i]) or ""
            assert current.startswith(previous) or previous.startswith(current[: len(previous)])
            if len(current) >= len(previous):
                previous = current
