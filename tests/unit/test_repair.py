"""Deterministic substitution repair.

Pure functions over lists: no database, no network, no model. That is the
whole point of retrieving eight candidates per slot up front -- by the time a
stop is found wrong, the replacement is already in hand.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from app.pipeline.models import (
    Candidate,
    Itinerary,
    PlanSpec,
    SlotSpec,
    Stop,
    UserConstraints,
    Violation,
)
from app.pipeline.repair import (
    REPAIRABLE_CHECKS,
    UNREPAIRABLE_CHECKS,
    hydrate_stop,
    repair,
    substitution_rationale,
)
from app.pipeline.validate import is_rationale_aligned

PID_A = "ChIJaaaaaaaaaaaaaaaaaaaaaa"
PID_B = "ChIJbbbbbbbbbbbbbbbbbbbbbb"
PID_C = "ChIJcccccccccccccccccccccc"
PID_D = "ChIJdddddddddddddddddddddd"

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
        "address": "123 Valencia St",
    }
    return Candidate(**{**base, **kw})


def _stop(place_id: str, slot: int = 0, **kw: Any) -> Stop:
    base: dict[str, Any] = {
        "place_id": place_id,
        "slot": slot,
        "name": "Original",
        "rationale": "Original is a fine bar.",
        "source": "google_places",
        "primary_type": "Cocktail Bar",
        "latitude": 37.78,
        "longitude": -122.41,
        "arrival_time": NOW,
    }
    return Stop(**{**base, **kw})


def _spec(n: int = 2, pinned: dict[int, str] | None = None) -> PlanSpec:
    pinned = pinned or {}
    return PlanSpec(
        start_time=NOW,
        constraints=UserConstraints(),
        slots=[
            SlotSpec(
                index=i,
                category="bar",
                query_text="drinks",
                keep_place_id=pinned.get(i),
            )
            for i in range(n)
        ],
    )


def _violation(slot: int | None, check: str = "temporal_coherence") -> Violation:
    return Violation(check=check, slot=slot, detail="x")


# --- the basic substitution ---------------------------------------------------


class TestSubstitution:
    def test_a_violating_stop_is_replaced_from_its_own_slots_list(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        candidates = {0: [_candidate(PID_A), _candidate(PID_C, "Replacement")], 1: []}

        repaired, unresolved = repair(itinerary, [_violation(0)], candidates, _spec())

        assert [s.place_id for s in repaired.stops] == [PID_C, PID_B]
        assert unresolved == []

    def test_the_substitute_is_the_next_unused_candidate_not_an_arbitrary_one(self):
        # Retrieval order is semantic-similarity order, so "next" means "best
        # remaining match". Skipping to a later one would quietly downgrade
        # the answer.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {
            0: [_candidate(PID_A), _candidate(PID_B, "Best"), _candidate(PID_C, "Worse")]
        }

        repaired, _ = repair(itinerary, [_violation(0)], candidates, _spec(n=1))

        assert repaired.stops[0].place_id == PID_B

    def test_a_place_already_in_the_itinerary_is_not_reused(self):
        # Two stops at the same venue is a worse answer than one flagged stop.
        itinerary = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        candidates = {1: [_candidate(PID_A), _candidate(PID_C, "Fresh")]}

        repaired, _ = repair(itinerary, [_violation(1)], candidates, _spec())

        assert repaired.stops[1].place_id == PID_C

    def test_the_replaced_venue_becomes_available_to_a_later_slot(self):
        # Once slot 0 gives up PID_A, nothing stops slot 1 from using it.
        itinerary = Itinerary(stops=[_stop(PID_A, 0), _stop(PID_B, 1)])
        candidates = {0: [_candidate(PID_C)], 1: [_candidate(PID_A)]}

        repaired, unresolved = repair(
            itinerary, [_violation(0), _violation(1)], candidates, _spec()
        )

        assert [s.place_id for s in repaired.stops] == [PID_C, PID_A]
        assert unresolved == []

    def test_one_swap_clears_every_violation_on_that_slot(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repaired, unresolved = repair(
            itinerary,
            [_violation(0, "temporal_coherence"), _violation(0, "category_compliance")],
            candidates,
            _spec(n=1),
        )

        assert repaired.stops[0].place_id == PID_B
        assert unresolved == []

    def test_the_input_itinerary_is_not_mutated(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repair(itinerary, [_violation(0)], candidates, _spec(n=1))

        assert itinerary.stops[0].place_id == PID_A

    def test_untouched_stops_are_left_exactly_as_they_were(self):
        keeper = _stop(PID_B, 1, name="Keeper", rationale="Keeper is great.")
        itinerary = Itinerary(stops=[_stop(PID_A, 0), keeper])
        candidates = {0: [_candidate(PID_C)]}

        repaired, _ = repair(itinerary, [_violation(0)], candidates, _spec())

        assert repaired.stops[1] == keeper


# --- what cannot be repaired --------------------------------------------------


class TestUnrepairable:
    def test_a_slot_with_no_candidates_left_reports_the_violation(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_A)]}  # the only option is the bad one

        repaired, unresolved = repair(itinerary, [_violation(0)], candidates, _spec(n=1))

        assert repaired.stops[0].place_id == PID_A
        assert [v.check for v in unresolved] == ["temporal_coherence"]

    def test_a_missing_candidate_list_reports_the_violation(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        repaired, unresolved = repair(itinerary, [_violation(0)], {}, _spec(n=1))
        assert repaired is itinerary
        assert len(unresolved) == 1

    @pytest.mark.parametrize("check", sorted(UNREPAIRABLE_CHECKS))
    def test_checks_that_no_swap_can_fix_pass_straight_through(self, check):
        # A missing stop cannot be conjured by swapping a different one, and a
        # stop pinned to a slot the plan never had has no list to draw from.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repaired, unresolved = repair(
            itinerary, [_violation(0, check)], candidates, _spec(n=1)
        )

        assert repaired.stops[0].place_id == PID_A
        assert [v.check for v in unresolved] == [check]

    def test_an_itinerary_wide_violation_has_no_slot_to_repair(self):
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repaired, unresolved = repair(
            itinerary, [_violation(None, "walking_budget_respected")], candidates, _spec(n=1)
        )

        assert repaired.stops[0].place_id == PID_A
        assert len(unresolved) == 1

    def test_an_unknown_check_is_refused_rather_than_guessed_at(self):
        # Substituting for a violation we do not understand still changes the
        # user's itinerary, and it might not even address the problem.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repaired, unresolved = repair(
            itinerary, [_violation(0, "some_future_check")], candidates, _spec(n=1)
        )

        assert repaired.stops[0].place_id == PID_A
        assert [v.check for v in unresolved] == ["some_future_check"]

    def test_a_pinned_slot_is_never_substituted(self):
        # Repairing a refinement turn by swapping the one place the user asked
        # to keep is not a repair.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}
        spec = _spec(n=1, pinned={0: PID_A})

        repaired, unresolved = repair(itinerary, [_violation(0)], candidates, spec)

        assert repaired.stops[0].place_id == PID_A
        assert len(unresolved) == 1

    def test_without_a_spec_nothing_is_treated_as_pinned(self):
        # The spec argument is optional so the eval harness can call repair
        # with candidate lists alone.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B)]}

        repaired, unresolved = repair(itinerary, [_violation(0)], candidates)

        assert repaired.stops[0].place_id == PID_B
        assert unresolved == []


# --- the rationale, which is where v1 got it wrong ----------------------------


class TestSubstituteRationale:
    def test_the_rationale_describes_the_replacement_not_what_it_replaced(self):
        # v1 wrote "Walking-distance alternative for {closed_stop.name}",
        # naming the place that was REMOVED. rationale_stop_alignment scores
        # that 0.0, so the repair created the next violation.
        substitute = _candidate(PID_B, "Trick Dog")
        rationale = substitution_rationale(substitute)

        assert "Trick Dog" in rationale
        assert "Original" not in rationale

    def test_a_substituted_stop_passes_the_alignment_check_it_used_to_fail(self):
        # The real assertion: not that the string looks right, but that the
        # very check v1's placeholder tripped now passes.
        itinerary = Itinerary(stops=[_stop(PID_A, 0)])
        candidates = {0: [_candidate(PID_B, "Zuni Cafe")]}

        repaired, _ = repair(itinerary, [_violation(0)], candidates, _spec(n=1))

        assert is_rationale_aligned(repaired.stops[0])

    def test_the_old_rationale_never_survives_a_substitution(self):
        itinerary = Itinerary(
            stops=[_stop(PID_A, 0, rationale="Original has the best negronis.")]
        )
        candidates = {0: [_candidate(PID_B, "Elsewhere")]}

        repaired, _ = repair(itinerary, [_violation(0)], candidates, _spec(n=1))

        assert "negronis" not in repaired.stops[0].rationale


# --- hydration copies, never invents ------------------------------------------


class TestHydrateStop:
    def test_every_field_comes_from_the_candidate(self):
        candidate = _candidate(PID_D, "Bar Part Time", rating=4.7, price_level=1)
        stop = hydrate_stop(candidate, slot=2, rationale="because")

        assert stop.slot == 2
        assert stop.place_id == PID_D
        assert stop.name == "Bar Part Time"
        assert stop.rating == 4.7
        assert stop.price_level == 1
        assert stop.latitude == candidate.lat
        assert stop.longitude == candidate.lng
        assert stop.address == candidate.address

    def test_source_is_carried_across_rather_than_defaulted(self):
        # The reason Candidate.source is required: a default anywhere on this
        # path would launder false provenance into a Stop.
        candidate = _candidate(PID_D, source="editorial")
        assert hydrate_stop(candidate, 0, "because").source == "editorial"

    def test_duration_follows_the_replacements_type_not_the_originals(self):
        # Swapping a 90-minute dinner for a 30-minute dessert must re-time the
        # rest of the evening, and that starts with the right duration here.
        bakery = _candidate(PID_D, primary_type="bakery")
        assert hydrate_stop(bakery, 0, "because").planned_duration_min == 30


def test_repairable_and_unrepairable_checks_do_not_overlap():
    # A check in both sets would make repair's behavior depend on the order of
    # two frozensets, which is not a decision anyone made.
    assert not (REPAIRABLE_CHECKS & UNREPAIRABLE_CHECKS)
