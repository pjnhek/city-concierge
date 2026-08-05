"""The call budget and the retry policy in `run_pipeline`.

Pure orchestration tests: every stage is substituted, because what is under
test is the SEQUENCE and the arithmetic of how many model calls it costs, not
what any stage returns. The stages have their own tests, and the whole thing
running for real against the corpus is tests/e2e/test_chat_pipeline.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.pipeline import run as run_module
from app.pipeline.models import (
    Candidate,
    Itinerary,
    PlanSpec,
    RetrievalResult,
    SlotSpec,
    Stop,
    UserConstraints,
    Violation,
)
from app.pipeline.run import MAX_COMPOSE_ATTEMPTS, run_pipeline
from app.pipeline.validate import ValidationResult

PID_A = "ChIJaaaaaaaaaaaaaaaaaaaaaa"
PID_B = "ChIJbbbbbbbbbbbbbbbbbbbbbb"
NOW = datetime(2026, 8, 5, 19, 0, tzinfo=timezone.utc)


def _spec() -> PlanSpec:
    return PlanSpec(
        start_time=NOW,
        constraints=UserConstraints(),
        slots=[SlotSpec(index=0, category="bar", query_text="drinks")],
    )


def _candidate(pid: str) -> Candidate:
    return Candidate(
        place_id=pid, name="Somewhere", source="google_places", open_at_target=True,
        lat=37.78, lng=-122.41, primary_type="Cocktail Bar",
    )


def _itinerary(pid: str) -> Itinerary:
    return Itinerary(
        stops=[
            Stop(
                slot=0, place_id=pid, name="Somewhere", rationale="Somewhere is good.",
                source="google_places", latitude=37.78, longitude=-122.41,
            )
        ],
        narrative="An evening.",
    )


@pytest.fixture
def stages(monkeypatch):
    """Substitute every stage; record what the orchestrator did."""
    state = {
        "compose_calls": 0,
        "parse_calls": 0,
        "compositions": [_itinerary(PID_A)],
        "validations": [ValidationResult()],
        "instructions": [],
    }

    async def parse_request(*_a, **_kw):
        state["parse_calls"] += 1
        return _spec()

    async def retrieve_candidates(_spec):
        return RetrievalResult(candidates={0: [_candidate(PID_A), _candidate(PID_B)]})

    async def compose_itinerary(*_a, extra_instructions=None, **_kw):
        index = state["compose_calls"]
        state["compose_calls"] += 1
        state["instructions"].append(extra_instructions)
        return state["compositions"][min(index, len(state["compositions"]) - 1)]

    def validate(_it, *_a, **_kw):
        index = min(state["validate_calls"], len(state["validations"]) - 1)
        state["validate_calls"] += 1
        return state["validations"][index]

    state["validate_calls"] = 0

    async def retime(it):
        return it

    async def enrich(it):
        return list(it.stops)

    monkeypatch.setattr(run_module, "parse_request", parse_request)
    monkeypatch.setattr(run_module, "retrieve_candidates", retrieve_candidates)
    monkeypatch.setattr(run_module, "compose_itinerary", compose_itinerary)
    monkeypatch.setattr(run_module, "validate", validate)
    monkeypatch.setattr(run_module, "retime", retime)
    monkeypatch.setattr(run_module, "_enrich_bookings", enrich)
    return state


def _violation() -> ValidationResult:
    return ValidationResult(
        violations=[Violation(check="temporal_coherence", slot=0, detail="closed")]
    )


class TestCallBudget:
    async def test_a_clean_request_costs_two_model_calls(self, stages):
        result = await run_pipeline("drinks", None, NOW)
        assert result.llm_calls == 2
        assert stages["compose_calls"] == 1

    async def test_an_unfixable_violation_costs_at_most_three(self, stages):
        # Every validation fails, so repair cannot help and the retry fires.
        stages["validations"] = [_violation()]
        result = await run_pipeline("drinks", None, NOW)

        assert result.llm_calls == 3, "parse + compose + one retry is the ceiling"
        assert stages["compose_calls"] == MAX_COMPOSE_ATTEMPTS

    async def test_there_is_no_path_to_a_fourth_call(self, stages):
        # The property that matters: v1 spent 3-8 sequential calls because the
        # model drove the loop. No input may reopen that door.
        stages["validations"] = [_violation()]
        result = await run_pipeline("drinks", None, NOW)
        assert result.llm_calls <= 3

    async def test_the_retry_is_told_what_was_wrong(self, stages):
        stages["validations"] = [_violation()]
        await run_pipeline("drinks", None, NOW)

        assert stages["instructions"][0] is None
        assert "temporal_coherence" in (stages["instructions"][1] or "") or "closed" in (
            stages["instructions"][1] or ""
        )


class TestRetryKeepsTheBestAttempt:
    async def test_a_worse_retry_is_discarded(self, stages):
        # A model told "your last answer had problems" can come back with
        # different, worse problems. Shipping the newer answer purely because
        # it is newer would make the retry a coin flip that sometimes costs
        # quality.
        worse = ValidationResult(
            violations=[
                Violation(check="temporal_coherence", slot=0, detail="closed"),
                Violation(check="category_compliance", slot=0, detail="wrong type"),
            ]
        )
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        # attempt 0: 1 violation, repair does not clear it (same result twice),
        # attempt 1: 2 violations.
        stages["validations"] = [_violation(), _violation(), worse, worse]

        result = await run_pipeline("drinks", None, NOW)

        assert [v for v in result.violations] == ["temporal_coherence"]
        assert result.itinerary.stops[0].place_id == PID_A

    async def test_a_better_retry_is_kept(self, stages):
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        stages["validations"] = [_violation(), _violation(), ValidationResult()]

        result = await run_pipeline("drinks", None, NOW)

        assert result.violations == []
        assert result.itinerary.stops[0].place_id == PID_B

    async def test_a_tie_keeps_the_attempt_the_user_already_watched_stream(self, stages):
        # Only the first attempt streams its narrative. On a tie, replacing it
        # would swap the prose out from under the reader for no gain.
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        stages["validations"] = [_violation(), _violation(), _violation(), _violation()]

        result = await run_pipeline("drinks", None, NOW)

        assert result.itinerary.stops[0].place_id == PID_A


class TestEventOrder:
    async def test_phases_are_emitted_in_pipeline_order(self, stages):
        seen: list[tuple[str, dict]] = []

        async def emit(event, data):
            seen.append((event, data))

        await run_pipeline("drinks", None, NOW, emit)

        phases = [d["phase"] for e, d in seen if e == "phase"]
        assert phases == ["parsing", "retrieving", "composing", "validating", "routing"]

    async def test_candidates_are_emitted_before_composing_starts(self, stages):
        seen: list[str] = []

        async def emit(event, data):
            seen.append(event if event != "phase" else f"phase:{data['phase']}")

        await run_pipeline("drinks", None, NOW, emit)

        assert seen.index("candidates") < seen.index("phase:composing")
