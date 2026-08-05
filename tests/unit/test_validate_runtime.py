"""The phase-04 runtime guard: `validate(it, spec, candidates)`.

`tests/unit/test_validate.py` covers the nine ported scalar scorers, which are
also the offline eval scorers. This file covers the thing built on top of them:
the function that turns scores into `Violation`s, attributes each to a slot so
`repair` can act on it, and — the part that is a deliberate product decision,
not a port — decides what happens when a check cannot run at all.

The split (chosen 2026-08-05, see PROGRESS.md):

  * The seven pure checks FAIL CLOSED. They touch no database, so the only way
    one raises is a real bug, and swallowing that would ship an unchecked
    itinerary. `no_hallucinated_place_ids` is the load-bearing one, and phase
    04's redefinition ("not in the candidate lists we provided") makes it pure,
    which is what makes failing closed free.
  * The two DB-backed checks FAIL OPEN, but must leave a user-visible caveat.
    A DB blip should not kill a request whose itinerary is otherwise valid; it
    must also never be silent.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.pipeline import validate as validate_module
from app.pipeline.models import (
    Candidate,
    Itinerary,
    PlanSpec,
    SlotSpec,
    Stop,
    UserConstraints,
)
from app.pipeline.validate import validate

PID_A = "ChIJaaaaaaaaaaaaaaaaaaaaaa"
PID_B = "ChIJbbbbbbbbbbbbbbbbbbbbbb"
PID_C = "ChIJcccccccccccccccccccccc"
GHOST = "ChIJghostghostghostghostgh"

NOW = datetime(2026, 8, 5, 19, 0, tzinfo=timezone.utc)


def _candidate(place_id: str, **kw: Any) -> Candidate:
    base: dict[str, Any] = {
        "place_id": place_id,
        "name": f"Place {place_id[-4:]}",
        "primary_type": "Restaurant",
        "rating": 4.5,
        "price_level": 2,
        "lat": 37.78,
        "lng": -122.41,
        "source": "google_places",
        "open_at_target": True,
    }
    return Candidate(**{**base, **kw})


def _stop(place_id: str, slot: int = 0, **kw: Any) -> Stop:
    base: dict[str, Any] = {
        "place_id": place_id,
        "slot": slot,
        "name": f"Place {place_id[-4:]}",
        "rationale": f"A solid restaurant, Place {place_id[-4:]}.",
        "source": "google_places",
        "primary_type": "Restaurant",
        "latitude": 37.78,
        "longitude": -122.41,
        "arrival_time": NOW,
    }
    return Stop(**{**base, **kw})


def _spec(n: int = 2, **constraint_kw: Any) -> PlanSpec:
    return PlanSpec(
        start_time=NOW,
        constraints=UserConstraints(**constraint_kw),
        slots=[
            SlotSpec(index=i, category="restaurant", query_text="dinner") for i in range(n)
        ],
    )


@pytest.fixture
def db_ok(monkeypatch):
    """Make the two DB-backed checks succeed without a database.

    They are separately and thoroughly tested in test_validate.py against a
    fake cursor; here they only need to not interfere.
    """
    monkeypatch.setattr(validate_module, "temporal_coherence", lambda _it: 1.0)
    monkeypatch.setattr(validate_module, "constraints_satisfied", lambda _it: 1.0)


@pytest.fixture
def db_down(monkeypatch):
    """Make every DB access raise, as a real outage would."""

    @contextmanager
    def _boom():
        raise OSError("connection refused")
        yield  # pragma: no cover

    monkeypatch.setattr(validate_module, "get_conn", _boom)


def _checks(violations) -> set[str]:
    return {v.check for v in violations}


# --- hallucinated place_ids: the load-bearing check ---------------------------


class TestHallucinatedPlaceIds:
    def test_clean_itinerary_has_no_violations(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        result = validate(it, _spec(), candidates)
        assert result.violations == []
        assert result.caveats == []

    def test_place_id_outside_the_candidate_lists_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(GHOST, 1)])
        result = validate(it, _spec(), candidates)
        assert "no_hallucinated_place_ids" in _checks(result.violations)

    def test_the_violation_names_the_offending_slot(self, db_ok):
        # repair substitutes from THIS slot's candidate list; without the slot
        # it would have to guess.
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(GHOST, 1)])
        result = validate(it, _spec(), candidates)
        offending = [v for v in result.violations if v.check == "no_hallucinated_place_ids"]
        assert [v.slot for v in offending] == [1]
        assert GHOST in offending[0].detail

    def test_a_real_place_from_the_wrong_slots_list_still_counts_as_provided(self, db_ok):
        # The rule the spec states is "appeared in the candidate lists it was
        # given", not "appeared in its own slot's list". Slot discipline is
        # category_compliance's job, and conflating the two would report a
        # confusing hallucination for a place we really did offer.
        candidates = {0: [_candidate(PID_A), _candidate(PID_B)], 1: [_candidate(PID_C)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        result = validate(it, _spec(), candidates)
        assert "no_hallucinated_place_ids" not in _checks(result.violations)

    def test_it_does_not_touch_the_database(self, db_down):
        # The whole point of the phase-04 redefinition: this check no longer
        # needs Postgres, so a DB outage cannot make it abstain.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(GHOST, 0)])
        result = validate(it, _spec(n=1), candidates)
        assert "no_hallucinated_place_ids" in _checks(result.violations)

    def test_empty_itinerary_is_not_a_hallucination(self, db_ok):
        result = validate(Itinerary(stops=[]), _spec(n=0), {})
        assert "no_hallucinated_place_ids" not in _checks(result.violations)


# --- fail-closed / fail-open semantics ----------------------------------------


class TestFailureModes:
    def test_db_outage_does_not_block_an_otherwise_valid_itinerary(self, db_down):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        result = validate(it, _spec(), candidates)
        assert result.violations == []

    def test_db_outage_is_never_silent(self, db_down):
        # price_level_max is what makes constraints_satisfied actually query;
        # with no constraint expressed it short-circuits to 1.0 and never
        # reaches Postgres, so it would have nothing to be unverified about.
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            constraints=UserConstraints(price_level_max=2),
            stops=[_stop(PID_A, 0), _stop(PID_B, 1)],
        )
        result = validate(it, _spec(price_level_max=2), candidates)
        # Both DB-backed checks abstained; both must say so to the user.
        assert result.unverified_checks == ["temporal_coherence", "constraints_satisfied"]
        assert len(result.caveats) == 2
        joined = " ".join(result.caveats).lower()
        assert "opening hours" in joined

    def test_a_check_that_needs_no_db_stays_silent_rather_than_inventing_a_caveat(self, db_down):
        # constraints_satisfied returns 1.0 without a query when the user
        # expressed no thresholds. That is a real answer, not an abstention,
        # and must not produce a caveat telling the user we failed to check
        # something there was nothing to check.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, 0)])
        result = validate(it, _spec(n=1), candidates)
        assert result.unverified_checks == ["temporal_coherence"]

    def test_a_pure_check_that_raises_fails_closed(self, monkeypatch, db_ok):
        # A pure check cannot fail for environmental reasons, so a raise is a
        # bug. Skipping it would ship an itinerary nothing checked.
        def _explode(_stop):
            raise RuntimeError("bug in the predicate")

        monkeypatch.setattr(validate_module, "is_rationale_aligned", _explode)
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, 0)])
        result = validate(it, _spec(n=1), candidates)
        assert "rationale_stop_alignment" in _checks(result.violations)
        assert result.caveats == []

    def test_caveats_are_not_violations(self, db_down):
        # A caveat must not drive repair: there is nothing to repair about a
        # database being down, and a bounded compose retry would be wasted.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, 0)])
        result = validate(it, _spec(n=1), candidates)
        assert result.caveats
        assert result.violations == []


# --- stop count vs honestly-dropped slots -------------------------------------


class TestStopCountAndDroppedSlots:
    def test_missing_stop_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            constraints=UserConstraints(num_stops=2),
            stops=[_stop(PID_A, 0)],
        )
        result = validate(it, _spec(num_stops=2), candidates)
        assert "stop_count_satisfied" in _checks(result.violations)

    def test_a_slot_the_ladder_honestly_dropped_is_not_a_violation(self, db_ok):
        # The ladder already reported this as a Relaxation and the user will
        # see it in the caveats. Reporting it a second time as a violation
        # would send repair chasing a stop that provably does not exist.
        candidates = {0: [_candidate(PID_A)], 1: []}
        it = Itinerary(
            constraints=UserConstraints(num_stops=2),
            stops=[_stop(PID_A, 0)],
        )
        result = validate(it, _spec(num_stops=2), candidates, unfilled_slots=[1])
        assert "stop_count_satisfied" not in _checks(result.violations)

    def test_stop_count_violation_is_itinerary_wide_not_per_slot(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(constraints=UserConstraints(num_stops=2), stops=[_stop(PID_A, 0)])
        result = validate(it, _spec(num_stops=2), candidates)
        stop_count = [v for v in result.violations if v.check == "stop_count_satisfied"]
        assert stop_count[0].slot is None


# --- slot attribution for the per-stop checks ---------------------------------


class TestSlotAttribution:
    def test_rationale_drift_names_its_slot(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            stops=[
                _stop(PID_A, 0),
                _stop(PID_B, 1, rationale="Walking-distance alternative for Somewhere Else"),
            ]
        )
        result = validate(it, _spec(), candidates)
        drift = [v for v in result.violations if v.check == "rationale_stop_alignment"]
        assert [v.slot for v in drift] == [1]

    def test_category_mismatch_names_its_slot(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["Restaurant", "Cocktail Bar"]),
            stops=[_stop(PID_A, 0), _stop(PID_B, 1, primary_type="Restaurant")],
        )
        result = validate(it, _spec(), candidates)
        mismatched = [v for v in result.violations if v.check == "category_compliance"]
        assert [v.slot for v in mismatched] == [1]

    def test_slot_attribution_survives_a_dropped_slot(self, db_ok):
        # With slot 1 dropped, the surviving stops are slots 0 and 2. A
        # positional read of requested_primary_types would compare stop #1
        # (slot 2, a bar) against requested[1] (the dropped dessert) and blame
        # the wrong slot.
        candidates = {0: [_candidate(PID_A)], 2: [_candidate(PID_C)]}
        it = Itinerary(
            constraints=UserConstraints(
                requested_primary_types=["Restaurant", "Dessert Shop", "Cocktail Bar"]
            ),
            stops=[_stop(PID_A, 0), _stop(PID_C, 2, primary_type="Cocktail Bar")],
        )
        result = validate(it, _spec(n=3), candidates, unfilled_slots=[1])
        assert "category_compliance" not in _checks(result.violations)


# --- itinerary-wide geometry --------------------------------------------------


class TestGeometry:
    def test_walking_budget_breach_is_reported(self, db_ok):
        far = {"latitude": 37.90, "longitude": -122.41}  # ~13 km north
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            constraints=UserConstraints(walking_budget_m=2400),
            stops=[_stop(PID_A, 0), _stop(PID_B, 1, **far)],
        )
        result = validate(it, _spec(), candidates)
        assert "walking_budget_respected" in _checks(result.violations)

    def test_a_walkable_pair_passes(self, db_ok):
        near = {"latitude": 37.781, "longitude": -122.411}
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1, **near)])
        result = validate(it, _spec(), candidates)
        assert "walking_budget_respected" not in _checks(result.violations)


# --- temporal coherence is the DB-backed one ----------------------------------


class TestTemporalCoherence:
    def test_a_closed_stop_is_a_violation_when_the_db_is_reachable(self, monkeypatch):
        monkeypatch.setattr(validate_module, "constraints_satisfied", lambda _it: 1.0)
        monkeypatch.setattr(validate_module, "temporal_coherence", lambda _it: 0.5)
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            stops=[_stop(PID_A, 0), _stop(PID_B, 1, arrival_time=NOW + timedelta(hours=3))]
        )
        result = validate(it, _spec(), candidates)
        assert "temporal_coherence" in _checks(result.violations)
        assert result.caveats == []
