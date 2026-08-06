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
    Relaxation,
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
    """A violation that survives repair but does NOT cause the stop to be dropped.

    `constraints_satisfied` is a compromise (slightly over budget), so the
    stop still ships. The retry tests below are about WHICH ATTEMPT wins, and
    using a drop-class violation like `temporal_coherence` would empty the
    itinerary and leave them asserting on a stop that correctly no longer
    exists. Dropping has its own tests in TestDroppingUnfixableStops.
    """
    return ValidationResult(
        violations=[Violation(check="constraints_satisfied", slot=0, detail="over budget")]
    )


def _retryable_violation() -> ValidationResult:
    """Drop-class, so it triggers a retry, but aimed at a slot with no stop.

    The retry only fires for violations that would otherwise cost a stop, and
    `_drop_unfixable_stops` removes the stop for the violated slot. Pointing
    this at slot 1 of a one-slot itinerary gives the retry tests below a
    reason to retry while leaving stop 0 in place to assert on -- otherwise
    they would be asserting on a stop the pipeline correctly deleted.
    """
    return ValidationResult(
        violations=[Violation(check="category_compliance", slot=1, detail="wrong type")]
    )


class TestCallBudget:
    async def test_a_clean_request_costs_two_model_calls(self, stages):
        result = await run_pipeline("drinks", None, NOW)
        assert result.llm_calls == 2
        assert stages["compose_calls"] == 1

    async def test_an_unfixable_violation_costs_at_most_three(self, stages):
        # Every validation fails, so repair cannot help and the retry fires.
        stages["validations"] = [_retryable_violation()]
        result = await run_pipeline("drinks", None, NOW)

        assert result.llm_calls == 3, "parse + compose + one retry is the ceiling"
        assert stages["compose_calls"] == MAX_COMPOSE_ATTEMPTS

    async def test_there_is_no_path_to_a_fourth_call(self, stages):
        # The property that matters: v1 spent 3-8 sequential calls because the
        # model drove the loop. No input may reopen that door.
        stages["validations"] = [_retryable_violation()]
        result = await run_pipeline("drinks", None, NOW)
        assert result.llm_calls <= 3

    async def test_the_retry_is_told_what_was_wrong(self, stages):
        stages["validations"] = [_retryable_violation()]
        await run_pipeline("drinks", None, NOW)

        assert stages["instructions"][0] is None
        assert "wrong type" in (stages["instructions"][1] or "")


class TestRetryKeepsTheBestAttempt:
    async def test_a_worse_retry_is_discarded(self, stages):
        # A model told "your last answer had problems" can come back with
        # different, worse problems. Shipping the newer answer purely because
        # it is newer would make the retry a coin flip that sometimes costs
        # quality.
        worse = ValidationResult(
            violations=[
                Violation(check="category_compliance", slot=1, detail="wrong type"),
                Violation(check="rationale_stop_alignment", slot=0, detail="vague"),
            ]
        )
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        # attempt 0: 1 violation, repair does not clear it (same result twice),
        # attempt 1: 2 violations.
        stages["validations"] = [
            _retryable_violation(), _retryable_violation(), worse, worse
        ]

        result = await run_pipeline("drinks", None, NOW)

        assert result.violations == ["category_compliance"]
        assert result.itinerary.stops[0].place_id == PID_A

    async def test_a_better_retry_is_kept(self, stages):
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        stages["validations"] = [
            _retryable_violation(), _retryable_violation(), ValidationResult()
        ]

        result = await run_pipeline("drinks", None, NOW)

        assert result.violations == []
        assert result.itinerary.stops[0].place_id == PID_B

    async def test_a_tie_keeps_the_attempt_the_user_already_watched_stream(self, stages):
        # Only the first attempt streams its narrative. On a tie -- the same
        # violations, of the same severity -- replacing it would swap the
        # prose out from under the reader for no gain.
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        stages["validations"] = [_retryable_violation()]

        result = await run_pipeline("drinks", None, NOW)

        assert result.itinerary.stops[0].place_id == PID_A

    async def test_a_retry_that_trades_a_missing_stop_for_a_compromise_wins(self, stages):
        """Equal violation COUNTS are not equal outcomes.

        Ranking on count alone put "you only gave me one of the two stops"
        level with "this bar is $5 over budget", so the retry that fixed the
        missing stop tied with the short itinerary and lost the tie-break --
        throwing away the model call `RETRY_WORTH_IT` had just spent. Costly
        violations (the ones that cost a stop) rank first now. Found by a
        cross-AI review.
        """
        short = ValidationResult(
            violations=[Violation(check="stop_count_satisfied", slot=None, detail="1 of 2")]
        )
        compromise = ValidationResult(
            violations=[Violation(check="constraints_satisfied", slot=0, detail="over budget")]
        )
        stages["compositions"] = [_itinerary(PID_A), _itinerary(PID_B)]
        # attempt 0 short (twice: repair cannot add a stop), attempt 1 complete
        # but over budget.
        stages["validations"] = [short, short, compromise, compromise]

        result = await run_pipeline("drinks", None, NOW)

        assert result.itinerary.stops[0].place_id == PID_B
        assert result.violations == ["constraints_satisfied"]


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


class TestDroppingUnfixableStops:
    """A stop nothing could fix is dropped, not shipped with a caveat.

    Product decision (2026-08-05): category and opening-hours failures mean
    "this is the wrong place" and "it is shut". Recommending a pizza shop for
    a vegan dessert request is not a weaker answer than saying nothing, it is
    a worse one. Budget and rating misses ARE compromises and still ship.
    """

    async def _run(self, stages, check: str):
        stages["validations"] = [
            ValidationResult(violations=[Violation(check=check, slot=0, detail="bad")])
        ]
        return await run_pipeline("drinks", None, NOW)

    @pytest.mark.parametrize(
        "check", ["category_compliance", "category_compliance_strict", "temporal_coherence"]
    )
    async def test_the_wrong_kind_of_place_or_a_closed_one_is_dropped(self, stages, check):
        result = await self._run(stages, check)
        assert result.itinerary.stops == []
        assert result.caveats, "dropping a stop silently is the bug this replaces"
        assert "left it out" in " ".join(result.caveats)

    @pytest.mark.parametrize("check", ["constraints_satisfied", "rationale_stop_alignment"])
    async def test_a_genuine_compromise_still_ships(self, stages, check):
        # Slightly over budget, or a clumsily worded reason, is something a
        # user would happily accept. Dropping those would turn a three-stop
        # request into a one-stop answer over a wording miss.
        result = await self._run(stages, check)
        assert len(result.itinerary.stops) == 1

    async def test_the_caveat_names_what_could_not_be_found(self, stages):
        result = await self._run(stages, "category_compliance")
        assert "drinks" in " ".join(result.caveats)

    async def test_a_clean_itinerary_loses_nothing(self, stages):
        result = await run_pipeline("drinks", None, NOW)
        assert len(result.itinerary.stops) == 1
        assert result.caveats == []

    async def test_a_pinned_slot_is_never_dropped(self, stages, monkeypatch):
        # The user explicitly asked to keep that place. Dropping it would
        # overrule an instruction rather than honour it; the pinned caveat
        # explains the problem instead.
        pinned_spec = PlanSpec(
            start_time=NOW,
            constraints=UserConstraints(),
            slots=[
                SlotSpec(index=0, category="bar", query_text="drinks", keep_place_id=PID_A)
            ],
        )

        async def parse_request(*_a, **_kw):
            return pinned_spec

        monkeypatch.setattr(run_module, "parse_request", parse_request)
        result = await self._run(stages, "temporal_coherence")

        assert len(result.itinerary.stops) == 1
        assert any("kept" in c for c in result.caveats)


class TestNarrativeMatchesTheItinerary:
    """Prose that names a stop the itinerary does not contain is a worse lie
    than the one dropping that stop fixed."""

    async def test_a_dropped_stop_does_not_survive_in_the_narrative(self, stages):
        stages["compositions"] = [
            Itinerary(
                stops=[
                    Stop(
                        slot=0, place_id=PID_A, name="Nobhill Pizza", rationale="Nobhill.",
                        source="google_places", latitude=37.78, longitude=-122.41,
                    )
                ],
                narrative="You can enjoy delightful treats at Nobhill Pizza.",
            )
        ]
        stages["validations"] = [
            ValidationResult(
                violations=[Violation(check="category_compliance", slot=0, detail="wrong")]
            )
        ]

        result = await run_pipeline("vegan dessert", None, NOW)

        assert result.itinerary.stops == []
        assert "Nobhill Pizza" not in result.itinerary.narrative
        assert result.itinerary.narrative.strip()

    async def test_an_untouched_itinerary_keeps_the_composers_prose(self, stages):
        result = await run_pipeline("drinks", None, NOW)
        assert result.itinerary.narrative == "An evening."


class TestRetryIsSpentOnlyWhereItHelps:
    async def test_a_compromise_does_not_buy_a_retry(self, stages):
        # Slightly over budget ships either way, so a second model call would
        # cost latency and change nothing.
        stages["validations"] = [
            ValidationResult(
                violations=[Violation(check="constraints_satisfied", slot=0, detail="$$")]
            )
        ]
        result = await run_pipeline("drinks", None, NOW)

        assert result.llm_calls == 2
        assert stages["compose_calls"] == 1

    async def test_a_stop_about_to_be_dropped_does_buy_a_retry(self, stages):
        # This is the case where a second opinion can still save the itinerary.
        stages["validations"] = [
            ValidationResult(
                violations=[Violation(check="category_compliance", slot=0, detail="wrong")]
            )
        ]
        result = await run_pipeline("drinks", None, NOW)

        assert result.llm_calls == 3
        assert stages["compose_calls"] == 2


class TestArrivalTimesAfterADrop:
    """Dropping a stop must re-chain the ones that remain.

    The times were seeded for the ORIGINAL stop list, so they carry the dwell
    time and the walk to places that are no longer in the itinerary. `retime`
    does not rescue this: it preserves `stops[0].arrival_time` by contract and
    bails entirely when fewer than two stops have coordinates.
    """

    def _three_slot_spec(self) -> PlanSpec:
        return PlanSpec(
            start_time=NOW,
            constraints=UserConstraints(),
            slots=[
                SlotSpec(index=i, category="restaurant", query_text=f"q{i}") for i in range(3)
            ],
        )

    def _three_stops(self) -> Itinerary:
        return Itinerary(
            stops=[
                Stop(
                    slot=i, place_id=f"ChIJ{'abc'[i] * 22}", name=f"Stop{i}",
                    rationale=f"Stop{i} is good.", source="google_places",
                    latitude=37.78 + i * 0.002, longitude=-122.41, planned_duration_min=60,
                )
                for i in range(3)
            ],
            narrative="Stop0 then Stop1 then Stop2.",
        )

    async def _drop(self, stages, monkeypatch, slot: int):
        spec = self._three_slot_spec()

        async def parse_request(*_a, **_kw):
            return spec

        monkeypatch.setattr(run_module, "parse_request", parse_request)
        stages["compositions"] = [self._three_stops()]
        stages["validations"] = [
            ValidationResult(
                violations=[Violation(check="category_compliance", slot=slot, detail="wrong")]
            )
        ]
        return await run_pipeline("x", None, NOW)

    async def test_dropping_the_first_stop_starts_the_evening_when_asked(
        self, stages, monkeypatch
    ):
        # The user asked to start at NOW. With stop 0 gone, the evening begins
        # at the next surviving stop -- it must not begin an hour late because
        # of a dwell at a place that is not in the itinerary.
        result = await self._drop(stages, monkeypatch, 0)
        assert [s.slot for s in result.itinerary.stops] == [1, 2]
        assert result.itinerary.stops[0].arrival_time == NOW

    async def test_dropping_a_middle_stop_pulls_the_later_ones_earlier(
        self, stages, monkeypatch
    ):
        # Stop 2 used to inherit stop 1's 60-minute dwell plus the walk to it.
        # With stop 1 gone the visitor really does arrive about an hour sooner,
        # and telling them 21:05 would send them to a place they reach at 20:05.
        result = await self._drop(stages, monkeypatch, 1)
        stop2 = result.itinerary.stops[1]
        assert stop2.slot == 2
        assert stop2.arrival_time is not None
        gap_min = (stop2.arrival_time - NOW).total_seconds() / 60
        assert 60 <= gap_min < 75, f"expected one dwell plus a short walk, got {gap_min:.0f} min"

    async def test_dropping_the_last_stop_leaves_the_others_alone(self, stages, monkeypatch):
        result = await self._drop(stages, monkeypatch, 2)
        assert [s.slot for s in result.itinerary.stops] == [0, 1]
        assert result.itinerary.stops[0].arrival_time == NOW

    async def test_the_rewritten_narrative_quotes_the_corrected_times(
        self, stages, monkeypatch
    ):
        # The deterministic narrative prints arrival times, so a stale chain
        # would be visible to the user in prose as well as in the stop list.
        result = await self._drop(stages, monkeypatch, 1)
        assert f"{result.itinerary.stops[1].arrival_time:%H:%M}" in result.itinerary.narrative


class TestSupersededNarrativeIsSignalled:
    """A client cannot unsee prose it already rendered.

    Only the FIRST composition streams. If a retry wins, or stops are dropped
    and the narrative is rewritten, the text on screen describes an evening we
    are no longer recommending. The client is told to replace it rather than
    left to infer it from the itinerary event.
    """

    async def _streamed(self, result_emit):
        sent: list[str] = []

        async def emit(event, data):
            if event == "delta":
                sent.append(data["text"])

        return sent, emit

    async def test_a_winning_retry_marks_the_streamed_prose_superseded(
        self, stages, monkeypatch
    ):
        first = Itinerary(stops=[_itinerary(PID_A).stops[0]], narrative="Start at Alpha.")
        second = Itinerary(stops=[_itinerary(PID_B).stops[0]], narrative="Start at Bravo.")
        stages["compositions"] = [first, second]
        stages["validations"] = [
            _retryable_violation(), _retryable_violation(), ValidationResult()
        ]

        async def compose(*_a, stream_cb=None, **_kw):
            index = stages["compose_calls"]
            stages["compose_calls"] += 1
            chosen = [first, second][min(index, 1)]
            if stream_cb is not None:
                await stream_cb(chosen.narrative)
            return chosen

        monkeypatch.setattr(run_module, "compose_itinerary", compose)
        result = await run_pipeline("x", None, NOW)

        assert result.itinerary.narrative == "Start at Bravo."
        assert result.narrative_superseded

    async def test_an_unchanged_narrative_is_not_marked_superseded(
        self, stages, monkeypatch
    ):
        # No false alarms: replacing identical text would make the client
        # flicker for nothing.
        only = _itinerary(PID_A)

        async def compose(*_a, stream_cb=None, **_kw):
            stages["compose_calls"] += 1
            if stream_cb is not None:
                await stream_cb(only.narrative)
            return only

        monkeypatch.setattr(run_module, "compose_itinerary", compose)
        result = await run_pipeline("x", None, NOW)

        assert not result.narrative_superseded

    async def test_nothing_streamed_means_nothing_to_supersede(self, stages):
        # /chat/sync never streams, so it must never ask a client to replace
        # text it was never sent.
        result = await run_pipeline("x", None, NOW)
        assert not result.narrative_superseded


class TestASilentlyShortItineraryIsAccountedFor:
    """A slot with no stop must never pass without comment.

    The relaxation ladder caveats the slots it drops, and the drop rule
    caveats and rewrites the prose for the stops it removes. The composer had
    no such rule: it can omit a slot outright, or name a `place_id` it was
    never offered -- which `hydrate` drops before validation ever sees it --
    and either way the itinerary shipped short in silence with prose still
    describing the venue that went missing. Found while triaging a cross-AI
    review, which had not reported it.
    """

    @pytest.fixture
    def two_slots(self, stages, monkeypatch):
        """A plan asking for two stops, against a composition that returns one."""
        spec = PlanSpec(
            start_time=NOW,
            constraints=UserConstraints(),
            slots=[
                SlotSpec(index=0, category="restaurant", query_text="dinner"),
                SlotSpec(index=1, category="bar", query_text="drinks"),
            ],
        )

        async def parse_request(*_a, **_kw):
            return spec

        monkeypatch.setattr(run_module, "parse_request", parse_request)
        return stages

    async def test_the_missing_slot_is_named_in_a_caveat(self, two_slots):
        result = await run_pipeline("dinner and drinks", None, NOW)

        assert len(result.itinerary.stops) == 1
        assert "drinks" in " ".join(result.caveats)

    async def test_the_narrative_no_longer_describes_the_stop_that_went_missing(
        self, two_slots
    ):
        result = await run_pipeline("dinner and drinks", None, NOW)

        assert result.itinerary.narrative != "An evening."
        assert "Somewhere" in result.itinerary.narrative
        assert "missing from this itinerary" in result.itinerary.narrative

    async def test_the_client_is_told_to_replace_the_prose_it_rendered(
        self, two_slots, monkeypatch
    ):
        """The rewrite is worthless if the browser keeps showing the old text."""
        only = _itinerary(PID_A)

        async def compose(*_a, stream_cb=None, **_kw):
            two_slots["compose_calls"] += 1
            if stream_cb is not None:
                await stream_cb(only.narrative)
            return only

        monkeypatch.setattr(run_module, "compose_itinerary", compose)
        result = await run_pipeline("dinner and drinks", None, NOW)

        assert result.narrative_superseded

    async def test_a_slot_the_ladder_already_explained_is_not_reported_twice(
        self, two_slots, monkeypatch
    ):
        """`unfilled_slots` already earns a per-slot caveat from the ladder."""

        async def retrieve(_spec):
            return RetrievalResult(
                candidates={0: [_candidate(PID_A)]}, unfilled_slots=[1]
            )

        monkeypatch.setattr(run_module, "retrieve_candidates", retrieve)
        result = await run_pipeline("dinner and drinks", None, NOW)

        assert not any("could not put together" in c for c in result.caveats)

    async def test_a_complete_itinerary_is_left_exactly_as_composed(self, stages):
        # One slot, one stop: nothing is missing, so the composer's own prose
        # must survive untouched.
        result = await run_pipeline("drinks", None, NOW)

        assert result.itinerary.narrative == "An evening."
        assert result.caveats == []


class TestAnOverBudgetWalkIsNotSilent:
    """The user said ten minutes; the route was 1.2 km and nothing said so.

    `walking_budget_respected` and `geographic_coherence` both fired and both
    were inert: they carry `slot=None`, so `repair` and the drop rule skip
    them, and neither is in `RETRY_WORTH_IT`. The violation names reached
    `/chat/sync` as `unresolved_checks`, which nothing renders. Live, the
    narrative went on to tell the user it had kept the evening "within your
    walking limit". Found by the phase-05 compose evals.
    """

    @pytest.fixture
    def far_apart(self, stages, monkeypatch):
        """Two stops ~1.5 km apart against an 800 m budget, via real geometry."""

        def _spec_800() -> PlanSpec:
            return PlanSpec(
                start_time=NOW,
                constraints=UserConstraints(walking_budget_m=800),
                slots=[
                    SlotSpec(index=0, category="restaurant", query_text="dinner"),
                    SlotSpec(index=1, category="dessert", query_text="dessert"),
                ],
            )

        async def parse_request(*_a, **_kw):
            return _spec_800()

        async def retrieve(_spec):
            return RetrievalResult(candidates={0: [_candidate(PID_A)], 1: [_candidate(PID_B)]})

        far = Itinerary(
            constraints=UserConstraints(walking_budget_m=800),
            stops=[
                Stop(
                    slot=0, place_id=PID_A, name="Dinner place", rationale="A restaurant.",
                    source="google_places", latitude=37.7600, longitude=-122.4200,
                ),
                Stop(
                    slot=1, place_id=PID_B, name="Dessert place", rationale="A dessert shop.",
                    source="google_places", latitude=37.7735, longitude=-122.4200,
                ),
            ],
            narrative="An evening.",
        )

        async def compose(*_a, **_kw):
            return far

        monkeypatch.setattr(run_module, "parse_request", parse_request)
        monkeypatch.setattr(run_module, "retrieve_candidates", retrieve)
        monkeypatch.setattr(run_module, "compose_itinerary", compose)
        return stages

    async def test_the_caveat_names_the_real_distance_and_the_budget(self, far_apart):
        result = await run_pipeline("dinner then dessert, ten minutes walk max", None, NOW)

        walk = [c for c in result.caveats if "walking between your stops" in c]
        assert walk, f"an over-budget route shipped with no caveat: {result.caveats}"
        assert "1.5 km" in walk[0]
        assert "800 m" in walk[0]

    async def test_a_route_inside_the_budget_says_nothing(self, stages):
        # The control. Every stop in `stages` shares one coordinate, so the
        # walk is zero and there is nothing to report.
        result = await run_pipeline("drinks", None, NOW)

        assert not any("walking between your stops" in c for c in result.caveats)


class TestRelaxationsAreCarriedStructurally:
    """The machine-readable half of the honesty story.

    `caveats` is prose, and prose is what a client renders, not what it can
    branch on. Phase 05's `relaxation_reported` gate compares the two lists
    against each other, so a run that reported a relaxation only in English
    would look identical to one that reported nothing.
    """

    @pytest.fixture
    def relaxed(self, stages, monkeypatch):
        applied = [
            Relaxation(slot=0, step="radius", detail="looked beyond the Mission"),
            Relaxation(slot=0, step="price", detail="included places one level up"),
        ]

        async def retrieve(_spec):
            return RetrievalResult(
                candidates={0: [_candidate(PID_A), _candidate(PID_B)]},
                relaxations=applied,
            )

        monkeypatch.setattr(run_module, "retrieve_candidates", retrieve)
        return applied

    async def test_every_applied_relaxation_reaches_the_result(self, relaxed):
        result = await run_pipeline("drinks", None, NOW)

        assert result.relaxations == relaxed

    async def test_the_structured_list_and_the_prose_describe_the_same_things(
        self, relaxed
    ):
        # The property the gate actually asserts: no relaxation is carried in
        # one channel and dropped from the other.
        result = await run_pipeline("drinks", None, NOW)

        for relaxation in result.relaxations:
            assert any(relaxation.detail in caveat for caveat in result.caveats)

    async def test_they_survive_the_nothing_was_found_path(self, stages, monkeypatch):
        # The early return for "no candidates anywhere" builds its own
        # PipelineResult and originally skipped this field entirely, which is
        # the one case where the user most needs to know how hard we looked.
        dropped = Relaxation(slot=0, step="slot_dropped", detail="could not find anything")

        async def retrieve(_spec):
            return RetrievalResult(relaxations=[dropped], unfilled_slots=[0])

        monkeypatch.setattr(run_module, "retrieve_candidates", retrieve)
        result = await run_pipeline("drinks", None, NOW)

        assert result.itinerary.stops == []
        assert result.relaxations == [dropped]
