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
    Violation,
)
from app.pipeline.validate import (
    ValidationResult,
    candidate_place_ids,
    hallucinated_stops,
    validate,
)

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
    monkeypatch.setattr(
        validate_module, "constraints_satisfied", lambda _it, *_a, **_kw: 1.0
    )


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
    """A closed stop must land on the SLOT that is closed.

    `repair` and `run._drop_unfixable_stops` both skip violations with
    `slot=None`, so an itinerary-wide `temporal_coherence` score can be
    neither substituted nor dropped -- which is most of what those two exist
    for. These tests pin the attribution itself, which nothing did before:
    the earlier version of the test below asserted only that the check name
    appeared, which the unattributable fallback satisfies too.
    """

    def test_a_closed_stop_is_attributed_to_its_own_slot(self, monkeypatch):
        monkeypatch.setattr(
        validate_module, "constraints_satisfied", lambda _it, *_a, **_kw: 1.0
    )
        monkeypatch.setattr(validate_module, "temporal_coherence", lambda _it: 0.5)
        shut = _stop(PID_B, 1, arrival_time=NOW + timedelta(hours=3))
        monkeypatch.setattr(validate_module, "closed_at_arrival", lambda _stops: [shut])
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), shut])

        result = validate(it, _spec(), candidates)

        closed = [v for v in result.violations if v.check == "temporal_coherence"]
        assert [v.slot for v in closed] == [1], "the drop rule needs the slot"
        assert result.caveats == []

    def test_a_closure_nobody_can_attribute_is_still_said_out_loud(self, monkeypatch):
        """The fallback path: we know something is shut, not which.

        The slotless violation it produces cannot be repaired or dropped, so
        the closed venue ships regardless. Silence would be the one outcome
        worse than shipping it.
        """
        monkeypatch.setattr(
        validate_module, "constraints_satisfied", lambda _it, *_a, **_kw: 1.0
    )
        monkeypatch.setattr(validate_module, "temporal_coherence", lambda _it: 0.5)

        def _blows_up(_stops):
            raise RuntimeError("db went away between the two queries")

        monkeypatch.setattr(validate_module, "closed_at_arrival", _blows_up)
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            stops=[_stop(PID_A, 0), _stop(PID_B, 1, arrival_time=NOW + timedelta(hours=3))]
        )

        result = validate(it, _spec(), candidates)

        closed = [v for v in result.violations if v.check == "temporal_coherence"]
        assert [v.slot for v in closed] == [None]
        assert any("check opening hours" in c for c in result.caveats)


# --- slot_in_spec: a stop attributed to a slot the plan never had -------------


class TestSlotInSpec:
    """A stop's slot must be one of the plan's own SlotSpec indices: repair has
    no candidate list to substitute from for an unplanned slot, and the
    frontend has no planned position to render it against."""

    def test_slot_above_the_planned_range_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, slot=5)])
        result = validate(it, _spec(n=2), candidates)
        assert "slot_in_spec" in _checks(result.violations)

    def test_negative_slot_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, slot=-1)])
        result = validate(it, _spec(n=2), candidates)
        assert "slot_in_spec" in _checks(result.violations)

    def test_a_slot_within_the_planned_range_is_clean(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, slot=0)])
        result = validate(it, _spec(n=2), candidates)
        assert "slot_in_spec" not in _checks(result.violations)

    def test_the_violation_names_the_offending_slot(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(stops=[_stop(PID_A, slot=5)])
        result = validate(it, _spec(n=2), candidates)
        offending = [v for v in result.violations if v.check == "slot_in_spec"]
        assert [v.slot for v in offending] == [5]


# --- pinned_slot_changed: refinement turns must leave un-mentioned slots alone -


def _spec_with_pinned_slot0(pinned_place_id: str, *, n: int = 2) -> PlanSpec:
    """A PlanSpec whose slot 0 is pinned via SlotSpec.keep_place_id.

    `_spec()` never sets `keep_place_id` (parse only sets it on a refinement
    turn), so this is a separate builder rather than a new `_spec()` kwarg
    that every other test would have to know defaults to None.
    """
    slots = [SlotSpec(index=i, category="restaurant", query_text="dinner") for i in range(n)]
    slots[0] = SlotSpec(
        index=0, category="restaurant", query_text="dinner", keep_place_id=pinned_place_id
    )
    return PlanSpec(start_time=NOW, constraints=UserConstraints(), slots=slots)


class TestPinnedSlotChanged:
    """The surviving half of v1's refinement_minimal_edit: parse pins every
    slot the user did not ask to change, and the composer is told to honor
    it — but told is not enforced. This check is the enforcement."""

    def test_pinned_slot_honored_has_no_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        result = validate(it, _spec_with_pinned_slot0(PID_A), candidates)
        assert "pinned_slot_changed" not in _checks(result.violations)

    def test_pinned_slot_came_back_with_a_different_place_id_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A), _candidate(PID_C)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_C, 0), _stop(PID_B, 1)])
        result = validate(it, _spec_with_pinned_slot0(PID_A), candidates)
        pinned = [v for v in result.violations if v.check == "pinned_slot_changed"]
        assert [v.slot for v in pinned] == [0]

    def test_pinned_slot_missing_from_the_itinerary_entirely_is_a_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_B, 1)])  # slot 0 never came back at all
        result = validate(it, _spec_with_pinned_slot0(PID_A), candidates)
        assert "pinned_slot_changed" in _checks(result.violations)

    def test_a_pinned_slot_the_ladder_dropped_is_not_a_violation(self, db_ok):
        # The ladder already reported slot 0 as a Relaxation and the user
        # already saw it in the caveats; flagging it again here would send
        # repair after a slot that provably has no candidates left.
        candidates = {0: [], 1: [_candidate(PID_B)]}
        it = Itinerary(stops=[_stop(PID_B, 1)])
        result = validate(it, _spec_with_pinned_slot0(PID_A), candidates, unfilled_slots=[0])
        assert "pinned_slot_changed" not in _checks(result.violations)


# --- category_mismatched_slots via validate: strict vs family scoring diverge -


class TestCategoryMismatchedSlotsStrictVsFamily:
    """category_matches_strict maps a small set of lowercase keywords (omakase,
    sushi, ramen, tacos, cocktails, dessert) to an exact primary_type
    whitelist and falls back to category_matches (family-level) for anything
    else. Both checks read the same `requested_primary_types[stop.slot]`."""

    def test_exact_strict_match_has_no_strict_violation(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["ramen"]),
            stops=[_stop(PID_A, 0, primary_type="Ramen Restaurant")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance_strict" not in _checks(result.violations)

    def test_a_keyword_the_family_table_cannot_read_abstains_instead_of_failing(self, db_ok):
        # "ramen" is a strict keyword but names no family, so family scoring
        # cannot interpret the request at all.
        #
        # This used to report a category_compliance violation for a stop the
        # strict check had just matched exactly, one line above. Two checks
        # disagreeing about the same correct stop is not a divergence worth
        # preserving -- it is a false violation, and one `repair` can never
        # clear because substituting any other place changes nothing about
        # whether "ramen" names a family. The family check now abstains on a
        # request it cannot read.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["ramen"]),
            stops=[_stop(PID_A, 0, primary_type="Ramen Restaurant")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)
        assert "category_compliance_strict" not in _checks(result.violations)

    def test_the_strict_check_still_catches_a_keyword_mismatch(self, db_ok):
        # Abstaining at the family level must not make the slot unchecked:
        # the strict table still has an opinion about "ramen".
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["ramen"]),
            stops=[_stop(PID_A, 0, primary_type="Ice Cream Shop")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance_strict" in _checks(result.violations)

    def test_an_unmapped_full_type_falls_back_to_family_for_both_checks(self, db_ok):
        # "Sushi Restaurant" is not a key in the strict keyword table (its
        # lowercase form has a space in it), so category_matches_strict
        # falls back to category_matches. Both should agree: same family
        # ("restaurant"), different exact type, so both pass.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
            stops=[_stop(PID_A, 0, primary_type="Ramen Restaurant")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)
        assert "category_compliance_strict" not in _checks(result.violations)

    def test_primary_type_none_is_a_mismatch_for_both_checks(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["Restaurant"]),
            stops=[_stop(PID_A, 0, primary_type=None)],
        )
        result = validate(it, _spec(n=1), candidates)
        checks = _checks(result.violations)
        assert "category_compliance" in checks
        assert "category_compliance_strict" in checks

    def test_empty_requested_primary_types_abstains_from_both_checks(self, db_ok):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=[]),
            stops=[_stop(PID_A, 0, primary_type=None)],
        )
        result = validate(it, _spec(n=1), candidates)
        checks = _checks(result.violations)
        assert "category_compliance" not in checks
        assert "category_compliance_strict" not in checks


# --- the check must accept what retrieval was allowed to offer ----------------


class TestCategoryComplianceMatchesTheRetrievalFilter:
    """The check reads BOTH columns, because the filter matched on both.

    It used to read `primary_type` alone against a hand-written list of
    eighteen Title Case values, while retrieval's family filter matched
    `types[] && ... OR primary_type = ANY(...)`. 801 corpus rows across 121
    primary types passed the filter and were then guaranteed to fail this
    check -- and since `category_compliance` is in `DROP_ON_VIOLATION`, the
    stop was not flagged, it was deleted.

    Every case below is a real shape from the corpus, and every one of them
    was a false violation before. Nothing in the 581-test suite failed when
    the predicate was fixed, which is the tell that none of it covered this.
    """

    def test_a_cuisine_outside_the_hand_written_list_is_still_a_restaurant(self, db_ok):
        # The live failure: "vegan dinner then a drink" dropped the dinner,
        # with this exact row sitting in the candidate list.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["restaurant"]),
            stops=[
                _stop(
                    PID_A,
                    0,
                    primary_type="Vegan Restaurant",
                    types=["restaurant", "vegan_restaurant", "food"],
                )
            ],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)

    def test_a_cafe_satisfies_a_dessert_slot_because_the_filter_offered_it(self, db_ok):
        # `_PRIMARY_TYPE_FAMILIES["dessert"]` lists Cafe and Coffee Shop in
        # both columns, so retrieval offers them for a dessert slot on
        # purpose. The old rule resolved "Cafe" to its CANONICAL family
        # ("cafe" wins on lookup priority) and rejected it -- asking whether
        # the place's one true family equals the request, rather than whether
        # the place is in the family requested.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["dessert"]),
            stops=[_stop(PID_A, 0, primary_type="Cafe", types=["cafe", "coffee_shop"])],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)

    def test_the_check_still_bites_on_a_genuine_mismatch(self, db_ok):
        # The reason not to simply delete the check. A pizza place is in
        # neither column of the dessert family.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["dessert"]),
            stops=[
                _stop(
                    PID_A,
                    0,
                    primary_type="Pizza Restaurant",
                    types=["restaurant", "pizza_restaurant"],
                )
            ],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" in _checks(result.violations)

    def test_a_place_with_neither_column_populated_is_a_mismatch(self, db_ok):
        # We cannot measure it and we cannot pass it -- unchanged from before.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["restaurant"]),
            stops=[_stop(PID_A, 0, primary_type=None, types=[])],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" in _checks(result.violations)

    def test_the_types_array_alone_is_enough_when_primary_type_is_unlisted(self, db_ok):
        # How the 801 rows pass: the array carries the family even though the
        # scalar column names a type nobody enumerated.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["bar"]),
            stops=[
                _stop(PID_A, 0, primary_type="Bar & Grill", types=["bar", "restaurant"])
            ],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)

    def test_no_strict_keyword_may_also_be_a_family_name(self):
        """The invariant that stops this recurring.

        `_STRICT_TYPE_KEYWORDS` exists for words the family table CANNOT
        express -- "omakase" is a dish, not a family. A key that is also a
        family name gives one request two different answers from two
        hand-maintained lists, which is exactly how "dessert" ended up meaning
        ten types to retrieval and three to the strict check.
        """
        from app.pipeline.filters import _PRIMARY_TYPE_FAMILIES
        from app.pipeline.validate import _STRICT_TYPE_KEYWORDS

        overlap = set(_STRICT_TYPE_KEYWORDS) & set(_PRIMARY_TYPE_FAMILIES)
        assert not overlap, (
            f"{sorted(overlap)} is both a strict keyword and a family; the two lists "
            "will disagree and category_compliance_strict drops the stop when they do"
        )

    def test_a_dessert_slot_accepts_the_whole_dessert_family_strictly_too(self, db_ok):
        # A Donut Shop is in `_PRIMARY_TYPE_FAMILIES["dessert"]`, so retrieval
        # offers it for a dessert slot. The old strict entry listed three
        # types and this was not one of them, so the stop was DROPPED --
        # category_compliance_strict is in DROP_ON_VIOLATION too.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["dessert"]),
            stops=[_stop(PID_A, 0, primary_type="Donut Shop", types=["donut_shop"])],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance_strict" not in _checks(result.violations)
        assert "category_compliance" not in _checks(result.violations)

    def test_the_strict_check_is_unaffected_and_still_holds_the_cuisine_line(self, db_ok):
        # Widening the family check must not widen the cuisine check with it,
        # or "omakase" would accept any restaurant.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["omakase"]),
            stops=[
                _stop(
                    PID_A,
                    0,
                    primary_type="Pizza Restaurant",
                    types=["restaurant", "pizza_restaurant"],
                )
            ],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance_strict" in _checks(result.violations)


# --- hallucinated_stops / candidate_place_ids as directly-imported functions --


class TestCandidatePlaceIdsAndHallucinatedStops:
    """Tested directly, not only through validate(), because repair (a future
    caller) needs the same primitives without paying for a full validate()
    run over every other check."""

    def test_candidate_place_ids_is_empty_for_an_empty_candidates_mapping(self):
        assert candidate_place_ids({}) == set()

    def test_candidate_place_ids_ignores_a_slot_with_no_candidates(self):
        candidates = {0: [], 1: [_candidate(PID_A)]}
        assert candidate_place_ids(candidates) == {PID_A}

    def test_candidate_place_ids_dedupes_a_place_id_offered_in_two_slots(self):
        # A place near two slot centroids can legitimately appear in both
        # retrieval lists; the allowed set must not double-count it.
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_A)]}
        assert candidate_place_ids(candidates) == {PID_A}

    def test_hallucinated_stops_is_empty_against_an_empty_itinerary(self):
        assert hallucinated_stops(Itinerary(stops=[]), {}) == []

    def test_hallucinated_stops_flags_every_stop_when_candidates_is_empty(self):
        it = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        flagged = hallucinated_stops(it, {})
        assert {s.place_id for s in flagged} == {PID_A, PID_B}

    def test_hallucinated_stops_ignores_a_stop_whose_place_id_is_offered_elsewhere(self):
        # Offered under slot 0's list, committed to slot 1 — still allowed,
        # since membership is checked across all slots (see
        # TestHallucinatedPlaceIds above for the same rule via validate()).
        candidates = {0: [_candidate(PID_A)], 1: []}
        it = Itinerary(stops=[_stop(PID_A, 1)])
        assert hallucinated_stops(it, candidates) == []


# --- ValidationResult.ok -------------------------------------------------------


class TestValidationResultOk:
    """`ok` is what the request path checks before returning a response. It
    must track violations only — a caveat is not a reason to fail a request
    whose itinerary is otherwise completely valid."""

    def test_ok_is_true_with_no_violations_and_no_caveats(self):
        assert ValidationResult().ok is True

    def test_ok_is_false_when_a_violation_is_present(self):
        result = ValidationResult(violations=[Violation(check="slot_in_spec", detail="x")])
        assert result.ok is False

    def test_a_caveat_alone_does_not_make_ok_false(self):
        # A DB outage produces a caveat, not a violation (see
        # TestFailureModes above). If a caveat could flip ok to False, an
        # unreachable Postgres would 500 an itinerary nothing else found
        # wrong with.
        result = ValidationResult(caveats=["I could not confirm opening hours just now."])
        assert result.ok is True


# --- multiple simultaneous violations ------------------------------------------


class TestMultipleSimultaneousViolations:
    def test_hallucination_rationale_drift_and_walking_budget_all_report_together(self, db_ok):
        # Each pure check in validate() is its own independent _closed() call
        # over the whole itinerary; nothing about finding one violation
        # should suppress another, even when they land on different stops.
        far = {"latitude": 37.90, "longitude": -122.41}  # ~13 km north of PID_B
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)]}
        it = Itinerary(
            constraints=UserConstraints(walking_budget_m=2400),
            stops=[
                _stop(PID_A, 0, rationale="Walking-distance alternative for Somewhere Else"),
                _stop(GHOST, 1, **far),
            ],
        )
        result = validate(it, _spec(), candidates)
        checks = _checks(result.violations)
        assert "no_hallucinated_place_ids" in checks
        assert "rationale_stop_alignment" in checks
        assert "walking_budget_respected" in checks


# --- geographic_coherence vs walking_budget_respected: different failure modes -


class TestGeographicCoherenceVsWalkingBudget:
    """geographic_coherence (per-leg budget = total / (num_stops - 1)) and
    walking_budget_respected (whole-trip total) are scored by two separate
    _scalar() checks in validate(), so a run can trip one without the other."""

    def test_one_bad_leg_fails_geographic_coherence_while_the_total_still_fits(self, db_ok):
        # per_leg_budget = 2400 / 2 legs = 1200m. Leg 1 (A -> B) blows well
        # past its own 1200m share; leg 2 (B -> C) is tiny. The SUM (~1900m)
        # still fits the whole-trip budget (2400m), so walking_budget_respected
        # passes even though geographic_coherence does not.
        candidates = {0: [_candidate(PID_A)], 1: [_candidate(PID_B)], 2: [_candidate(PID_C)]}
        it = Itinerary(
            constraints=UserConstraints(walking_budget_m=2400),
            stops=[
                _stop(PID_A, 0),  # latitude=37.78 (the _stop() default)
                _stop(PID_B, 1, latitude=37.796),  # ~1780m north of PID_A
                _stop(PID_C, 2, latitude=37.797),  # ~110m further north
            ],
        )
        result = validate(it, _spec(n=3), candidates)
        checks = _checks(result.violations)
        assert "geographic_coherence" in checks
        assert "walking_budget_respected" not in checks

    # The reverse direction (walking_budget_respected fails while
    # geographic_coherence passes) is not constructible: geographic_coherence
    # requires every MEASURED leg to individually fit total_budget / L (L =
    # num_stops - 1, all legs including any unmeasured ones), so if every
    # measured leg passes, their sum can never exceed L * (total_budget / L)
    # = total_budget. Whenever geographic_coherence is fully satisfied,
    # walking_budget_respected is provably satisfied too. See the PR
    # description for the full argument; no test is written for it because
    # it would never fail for a reason the app got wrong.


class TestRequestedCategorySpellings:
    """Regression: a bare family name was a violation on every request.

    `SlotSpec.category` documents three legal spellings, and `parse` emits the
    bare family name because that is what a model naturally produces for
    "dinner, then drinks". Retrieval understood it; validation resolved it
    through `family_of`, which only knows the Title Case values that come out
    of the `primary_type` column. So a perfectly good bar in a slot
    categorised "bar" was reported as a category violation on every single
    request, and `repair` was sent after a mismatch that never happened.

    It hid for so long because the two sides had separate lookups and every
    existing test used the Title Case spelling.
    """

    @pytest.mark.parametrize(
        ("requested", "primary_type"),
        [
            ("bar", "Cocktail Bar"),
            ("restaurant", "Italian Restaurant"),
            ("cafe", "Coffee Shop"),
            ("dessert", "Ice Cream Shop"),
            ("Cocktail Bar", "Cocktail Bar"),
            ("wine_bar", "Wine Bar"),
        ],
    )
    def test_every_legal_spelling_of_a_matching_category_is_clean(
        self, db_ok, requested, primary_type
    ):
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=[requested]),
            stops=[_stop(PID_A, 0, primary_type=primary_type)],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)

    def test_a_genuine_mismatch_is_still_caught_in_the_bare_spelling(self, db_ok):
        # The fix must not turn the check off; it only stops it misfiring.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["dessert"]),
            stops=[_stop(PID_A, 0, primary_type="Cocktail Bar")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" in _checks(result.violations)

    def test_an_uninterpretable_category_abstains_rather_than_blaming_the_stop(self, db_ok):
        # "brunch spot" names no family and no strict keyword. We cannot tell
        # what was asked for, so we cannot claim the stop is wrong -- and a
        # permanent false violation is one `repair` could never clear.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["brunch spot"]),
            stops=[_stop(PID_A, 0, primary_type="Italian Restaurant")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance" not in _checks(result.violations)
        assert "category_compliance_strict" not in _checks(result.violations)

    def test_a_cuisine_keyword_is_still_checked_strictly(self, db_ok):
        # "omakase" names no family, so family scoring abstains, but the
        # strict keyword table can check it and must keep doing so.
        candidates = {0: [_candidate(PID_A)]}
        it = Itinerary(
            constraints=UserConstraints(requested_primary_types=["omakase"]),
            stops=[_stop(PID_A, 0, primary_type="Cocktail Bar")],
        )
        result = validate(it, _spec(n=1), candidates)
        assert "category_compliance_strict" in _checks(result.violations)


def test_retrieval_and_validation_agree_on_what_a_category_means():
    """The two sides must resolve a requested category identically.

    They disagreed before, silently, and the only symptom was a violation on
    every request. Comparing the resolvers directly is what stops the two from
    drifting apart again the next time one of them grows a special case.
    """
    from app.pipeline.filters import family_for_request
    from app.pipeline.retrieve import _base_filters

    for category, expected in [
        ("bar", "bar"),
        ("restaurant", "restaurant"),
        ("dessert", "dessert"),
        ("cafe", "cafe"),
        ("Cocktail Bar", "bar"),
        ("brunch spot", None),
    ]:
        spec = PlanSpec(
            start_time=NOW,
            constraints=UserConstraints(),
            slots=[SlotSpec(index=0, category=category, query_text="x")],
        )
        retrieval_family = _base_filters(spec, spec.slots[0], NOW).primary_type_family
        assert retrieval_family == expected
        assert family_for_request(category) == expected
