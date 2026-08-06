"""Unit tests for app.pipeline.validate.

Pure functions get pure tests. SQL paths get mocked via a fake psycopg2
cursor/connection through the `patch_db` fixture below — no real Postgres
involved, and no network. Every DB-touching check is exercised through the
same fake so the test surface matches how `get_conn` is actually used:
context manager -> cursor -> execute -> fetchall.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.pipeline import validate
from app.pipeline.models import Itinerary, Relaxation, Stop, UserConstraints

# --- DB fakes -----------------------------------------------------------------


class _FakeCursor:
    def __init__(self, queue: list[list[Any]]) -> None:
        self.queue = list(queue)
        self.executed: list[tuple[str, list]] = []
        self._next: list[Any] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: list) -> None:
        self.executed.append((sql, list(params)))
        self._next = self.queue.pop(0) if self.queue else []

    def fetchall(self) -> list:
        return self._next


class _FakeConn:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self, **_kw: Any) -> _FakeCursor:
        return self._cursor


@pytest.fixture
def patch_db(monkeypatch):
    """Patch validate.get_conn to yield a controllable fake cursor.

    `rows_per_execute` is a list of result sets, one per `execute` call the
    check under test makes (every check here issues exactly one query, so
    tests pass a single-element list).
    """

    def _patch(rows_per_execute: list[list]) -> _FakeCursor:
        cursor = _FakeCursor(rows_per_execute)
        conn = _FakeConn(cursor)

        @contextmanager
        def _get_conn():
            yield conn

        monkeypatch.setattr(validate, "get_conn", _get_conn)
        return cursor

    return _patch


def _stop(
    place_id: str = "ChIJtest_p1_aaaaaaaa",
    *,
    arrival: datetime | None = None,
    lat: float | None = None,
    lng: float | None = None,
    name: str | None = None,
    rationale: str = "",
    primary_type: str | None = None,
    types: list[str] | None = None,
    slot: int = 0,
) -> Stop:
    return Stop(
        place_id=place_id,
        name=name if name is not None else place_id.upper(),
        source="google_places",
        rationale=rationale,
        arrival_time=arrival,
        latitude=lat,
        longitude=lng,
        primary_type=primary_type,
        types=types or [],
        slot=slot,
    )


# --- no_hallucinated_place_ids -------------------------------------------------


def test_no_hallucinated_passes_when_all_resolve(patch_db) -> None:
    patch_db([[("ChIJtest_p1_aaaaaaaa",), ("ChIJtest_p2_aaaaaaaa",)]])
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa"), _stop("ChIJtest_p2_aaaaaaaa")])
    assert validate.no_hallucinated_place_ids(itinerary) == 1.0


def test_no_hallucinated_fails_when_any_missing(patch_db) -> None:
    """One missing place_id is critical -- score drops to 0."""
    patch_db([[("ChIJtest_p1_aaaaaaaa",)]])
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa"), _stop("ChIJtest_p2_aaaaaaaa")])
    assert validate.no_hallucinated_place_ids(itinerary) == 0.0


def test_no_hallucinated_returns_one_for_empty_stops() -> None:
    """Vacuous truth -- empty itinerary has no hallucinations."""
    assert validate.no_hallucinated_place_ids(Itinerary()) == 1.0


# --- stop_count_satisfied -------------------------------------------------------


def test_stop_count_satisfied_passes_without_explicit_request() -> None:
    assert validate.stop_count_satisfied(Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa")])) == 1.0


def test_stop_count_satisfied_fails_on_mismatch() -> None:
    itinerary = Itinerary(
        stops=[_stop("ChIJtest_p1_aaaaaaaa"), _stop("ChIJtest_p2_aaaaaaaa")],
        constraints=UserConstraints(num_stops=3),
    )
    assert validate.stop_count_satisfied(itinerary) == 0.0


def test_stop_count_satisfied_passes_on_exact_match() -> None:
    itinerary = Itinerary(
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa"),
            _stop("ChIJtest_p2_aaaaaaaa"),
            _stop("ChIJtest_p3_aaaaaaaa"),
        ],
        constraints=UserConstraints(num_stops=3),
    )
    assert validate.stop_count_satisfied(itinerary) == 1.0


# --- temporal_coherence ---------------------------------------------------------


def test_temporal_returns_one_when_no_arrival_times() -> None:
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa"), _stop("ChIJtest_p2_aaaaaaaa")])
    # No DB call needed -- function short-circuits before touching get_conn.
    assert validate.temporal_coherence(itinerary) == 1.0


def test_temporal_fractional_when_some_closed(patch_db) -> None:
    """One coalesced query returns one row per matched stop.

    Rows are keyed by ORDINALITY (1-based), not by place_id -- see
    `_openness_at_arrival`. The fake mirrors that shape.
    """
    arrival = datetime(2026, 5, 1, 19, 0, tzinfo=timezone.utc)
    patch_db([[{"idx": 1, "is_open": True}, {"idx": 2, "is_open": False}]])
    itinerary = Itinerary(
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", arrival=arrival),
            _stop("ChIJtest_p2_aaaaaaaa", arrival=arrival + timedelta(hours=2)),
        ]
    )
    assert validate.temporal_coherence(itinerary) == 0.5


def test_the_same_place_twice_is_judged_at_each_arrival_separately(patch_db) -> None:
    """Regression: results were keyed by place_id, so two rows collapsed to one.

    A venue that is both a restaurant and a bar can be offered for two slots,
    and the composer can pick it twice. Keyed by place_id, the 22:00 "closed"
    row overwrote the 19:00 "open" row (or the reverse, depending on the plan),
    so `closed_at_arrival` either condemned the open sitting -- and
    `_drop_unfixable_stops` deleted a perfectly good stop -- or cleared the
    shut one and shipped it. Found by a cross-AI review, reproduced against the
    corpus.
    """
    same = "ChIJtest_p1_aaaaaaaa"
    arrival = datetime(2026, 5, 1, 19, 0, tzinfo=timezone.utc)
    patch_db([[{"idx": 1, "is_open": True}, {"idx": 2, "is_open": False}]])
    stops = [
        _stop(same, arrival=arrival),
        _stop(same, arrival=arrival + timedelta(hours=7)),
    ]

    shut = validate.closed_at_arrival(stops)

    assert [s.arrival_time for s in shut] == [arrival + timedelta(hours=7)]


def test_temporal_treats_missing_row_as_open(patch_db) -> None:
    """A stop whose place_id has no places_raw row is absent from the JOIN
    result; missing hours data must not be treated as closed."""
    arrival = datetime(2026, 5, 1, 19, 0, tzinfo=timezone.utc)
    patch_db([[]])  # JOIN returned zero rows
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa", arrival=arrival)])
    assert validate.temporal_coherence(itinerary) == 1.0


# --- geographic_coherence --------------------------------------------------------


def test_geographic_perfect_when_close() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=2400),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41),
            _stop("ChIJtest_p2_aaaaaaaa", lat=37.781, lng=-122.411),
        ],
    )
    assert validate.geographic_coherence(itinerary) == 1.0


def test_geographic_fractional_when_one_leg_too_long() -> None:
    """Per-leg budget = 2400/2 = 1200m. Leg 1 is short, leg 2 is ~1.5km."""
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=2400),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41),
            _stop("ChIJtest_p2_aaaaaaaa", lat=37.781, lng=-122.411),  # tiny hop
            _stop("ChIJtest_p3_aaaaaaaa", lat=37.794, lng=-122.41),  # ~1.5km from p2
        ],
    )
    assert validate.geographic_coherence(itinerary) == 0.5


def test_geographic_skips_pairs_missing_coords() -> None:
    """Pairs without coordinates aren't measurable -- score on what we can."""
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=2400),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41),
            _stop("ChIJtest_p2_aaaaaaaa"),  # no coords
            _stop("ChIJtest_p3_aaaaaaaa", lat=37.781, lng=-122.411),
        ],
    )
    # Neither leg measurable -- both legs touch the coordinate-less stop.
    assert validate.geographic_coherence(itinerary) == 1.0


def test_geographic_returns_one_for_single_stop() -> None:
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41)])
    assert validate.geographic_coherence(itinerary) == 1.0


# --- walking_budget_respected -----------------------------------------------------


def test_walking_budget_respected_when_under() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=2400),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41),
            _stop("ChIJtest_p2_aaaaaaaa", lat=37.781, lng=-122.411),
        ],
    )
    assert validate.walking_budget_respected(itinerary) == 1.0


def test_walking_budget_violated_when_over() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=100),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.78, lng=-122.41),
            _stop("ChIJtest_p2_aaaaaaaa", lat=37.80, lng=-122.41),  # ~2.2km
        ],
    )
    assert validate.walking_budget_respected(itinerary) == 0.0


def test_walking_budget_is_total_not_per_leg() -> None:
    """geographic_coherence divides the budget per leg; walking_budget_respected
    does not -- three short legs that individually fit can still blow the total."""
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=1000),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", lat=37.780, lng=-122.410),
            _stop("ChIJtest_p2_aaaaaaaa", lat=37.784, lng=-122.410),  # ~445m
            _stop("ChIJtest_p3_aaaaaaaa", lat=37.788, lng=-122.410),  # ~445m more, total ~890m
            _stop("ChIJtest_p4_aaaaaaaa", lat=37.792, lng=-122.410),  # ~445m more, total ~1.3km
        ],
    )
    assert validate.walking_budget_respected(itinerary) == 0.0


def test_walking_budget_skips_pairs_missing_coords() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(walking_budget_m=100),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa"),  # no coords
            _stop("ChIJtest_p2_aaaaaaaa"),  # no coords
        ],
    )
    assert validate.walking_budget_respected(itinerary) == 1.0


# --- constraints_satisfied ---------------------------------------------------------


def test_constraints_satisfied_full_pass(patch_db) -> None:
    patch_db(
        [
            [
                {
                    "place_id": "ChIJtest_p1_aaaaaaaa",
                    "price_rank": 2,
                    "rating": 4.5,
                    "user_rating_count": 200,
                    "neighborhood": "Mission",
                    "formatted_address": "x",
                }
            ]
        ]
    )
    itinerary = Itinerary(
        constraints=UserConstraints(
            price_level_max=3,
            min_rating=4.0,
            min_user_rating_count=50,
            neighborhood="Mission",
        ),
        stops=[_stop("ChIJtest_p1_aaaaaaaa")],
    )
    assert validate.constraints_satisfied(itinerary) == 1.0


def test_constraints_satisfied_partial(patch_db) -> None:
    """Place is OK on rating + neighborhood but blows the price cap."""
    patch_db(
        [
            [
                {
                    "place_id": "ChIJtest_p1_aaaaaaaa",
                    "price_rank": 4,  # over cap of 2
                    "rating": 4.5,
                    "user_rating_count": 200,
                    "neighborhood": "Mission",
                    "formatted_address": "x",
                }
            ]
        ]
    )
    itinerary = Itinerary(
        constraints=UserConstraints(
            price_level_max=2,
            min_rating=4.0,
            min_user_rating_count=50,
            neighborhood="Mission",
        ),
        stops=[_stop("ChIJtest_p1_aaaaaaaa")],
    )
    # 3 of 4 expressed constraints satisfied = 0.75
    assert validate.constraints_satisfied(itinerary) == pytest.approx(0.75)


def test_constraints_satisfied_skips_a_constraint_the_ladder_already_reported(
    patch_db,
) -> None:
    """A compromise the user was told about is not also a violation.

    The ladder widened past Bayview and said so in a caveat; scoring the
    resulting stop as a neighborhood miss reports the same thing twice, once
    as an apology and once as a fault. Same rule `validate`'s `unfilled_slots`
    argument already applies to the ladder's other output.
    """
    rows = [
        [
            {
                "place_id": "ChIJtest_p1_aaaaaaaa",
                "price_rank": 2,
                "rating": 4.5,
                "user_rating_count": 200,
                "neighborhood": "Dogpatch",  # not what was asked for
                "formatted_address": "x",
            }
        ]
    ]
    itinerary = Itinerary(
        constraints=UserConstraints(neighborhood="Bayview", price_level_max=3),
        stops=[_stop("ChIJtest_p1_aaaaaaaa")],
    )

    patch_db(rows)
    # Unreported: one of two expressed constraints missed.
    assert validate.constraints_satisfied(itinerary) == pytest.approx(0.5)

    patch_db(rows)
    relaxed = validate.relaxed_constraints_by_slot(
        [Relaxation(slot=0, step="radius", detail="looked beyond Bayview")]
    )
    # Reported: the neighborhood is out of scope, price still counts and passes.
    assert validate.constraints_satisfied(itinerary, relaxed) == 1.0


def test_category_compliance_skips_a_slot_whose_category_names_no_family() -> None:
    """`attraction` is one of six categories `parse` can emit and names no family.

    The runtime guard learned to abstain on an uninterpretable category; these
    two offline scorers did not, so every itinerary containing an `attraction`
    or `other` slot was marked down. Live, "an art museum tomorrow afternoon,
    then get coffee" returned the Asian Art Museum followed by a coffee shop
    and scored 0.5 on both -- a false violation on a flawless answer.
    """
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["attraction", "cafe"]),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", primary_type="Art museum", slot=0),
            _stop("ChIJtest_p2_aaaaaaaa", primary_type="Coffee Shop", slot=1),
        ],
    )
    assert validate.category_compliance(itinerary) == 1.0
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_abstains_when_no_slot_can_be_interpreted() -> None:
    # Nothing was measured, so there is no score to report. Returning 1.0 here
    # would claim a clean sheet on evidence nobody collected.
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["attraction"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Art museum")],
    )
    assert validate.category_compliance(itinerary) is None
    assert validate.category_compliance_strict(itinerary) is None


def test_an_uninterpretable_slot_does_not_hide_a_real_mismatch_elsewhere() -> None:
    # Skipping the unreadable slot must not skip the readable one with it.
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["attraction", "cafe"]),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", primary_type="Art museum", slot=0),
            _stop("ChIJtest_p2_aaaaaaaa", primary_type="Pizza Restaurant", slot=1),
        ],
    )
    assert validate.category_compliance(itinerary) == pytest.approx(0.5)


def test_a_short_itinerary_still_dilutes_when_a_readable_slot_was_measured() -> None:
    # Two slots requested, one stop committed. The measurable slot passes, but
    # the missing stop must still cost, or a run could drop stops and score
    # 1.0 on what remains.
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["cafe", "attraction"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Coffee Shop", slot=0)],
    )
    assert validate.category_compliance(itinerary) == pytest.approx(0.5)


def test_a_short_itinerary_whose_only_measurable_slot_is_missing_abstains() -> None:
    # The mirror image: the one stop present sits in an unreadable slot, so
    # nothing about categories was measured at all. Abstaining is the honest
    # answer -- scoring 0.5 would attribute a category failure to a slot we
    # cannot read, and the missing stop is `stop_count_satisfied`'s to report.
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["attraction", "cafe"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Art museum", slot=0)],
    )
    assert validate.category_compliance(itinerary) is None


def test_a_softened_query_relaxes_no_scored_constraint(patch_db) -> None:
    # Only `radius` and `price` give up something this scorer measures.
    # `specificity` rewrites the query text and `slot_dropped` removes the
    # stop; treating either as an excuse would silently stop scoring a
    # constraint the user never conceded.
    assert validate.relaxed_constraints_by_slot(
        [
            Relaxation(slot=0, step="specificity", detail="broadened the search"),
            Relaxation(slot=1, step="slot_dropped", detail="could not find anything"),
        ]
    ) == {}


def test_constraints_satisfied_neighborhood_falls_back_to_address(patch_db) -> None:
    """When the structured neighborhood column is empty, address ILIKE wins."""
    patch_db(
        [
            [
                {
                    "place_id": "ChIJtest_p1_aaaaaaaa",
                    "price_rank": None,
                    "rating": None,
                    "user_rating_count": None,
                    "neighborhood": None,
                    "formatted_address": "1 Main St, North Beach, SF",
                }
            ]
        ]
    )
    itinerary = Itinerary(
        constraints=UserConstraints(neighborhood="North Beach"),
        stops=[_stop("ChIJtest_p1_aaaaaaaa")],
    )
    assert validate.constraints_satisfied(itinerary) == 1.0


def test_constraints_satisfied_skips_hallucinated_pids(patch_db) -> None:
    """Stops whose place_id isn't in the DB row dump aren't scored here --
    that's no_hallucinated_place_ids' job."""
    patch_db([[]])  # no rows
    itinerary = Itinerary(
        constraints=UserConstraints(price_level_max=2),
        stops=[_stop("ChIJtest_p1_aaaaaaaa"), _stop("ChIJtest_p2_aaaaaaaa")],
    )
    # No rows = no scoring possible -- return 1.0 vacuously.
    assert validate.constraints_satisfied(itinerary) == 1.0


def test_constraints_satisfied_returns_one_when_nothing_expressed(patch_db) -> None:
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa")])
    assert validate.constraints_satisfied(itinerary) == 1.0


def test_constraints_satisfied_returns_one_for_empty_stops() -> None:
    itinerary = Itinerary(constraints=UserConstraints(price_level_max=2))
    assert validate.constraints_satisfied(itinerary) == 1.0


# --- category_compliance (loose, family-level) -------------------------------------


def test_category_compliance_abstains_when_no_requested_types() -> None:
    """Empty requested_primary_types -> 1.0 (the user gave no slot info)."""
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=[]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance(itinerary) == 1.0


def test_category_compliance_returns_none_for_empty_stops() -> None:
    """Zero-stop runs abstain (None), even when the user did name slots --
    this must not collapse to a perfect 1.0."""
    itinerary = Itinerary(constraints=UserConstraints(requested_primary_types=["omakase"]))
    assert validate.category_compliance(itinerary) is None


def test_category_compliance_single_exact_family_match() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance(itinerary) == 1.0


def test_category_compliance_family_level_match_ignores_specific_cuisine() -> None:
    """Loose scoring is family-level: any restaurant matches any requested
    restaurant slot, unlike category_compliance_strict."""
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Pizza Restaurant")],
    )
    assert validate.category_compliance(itinerary) == 1.0


def test_category_compliance_length_mismatch_dilutes_score() -> None:
    """More committed stops than named slots: the extra stop is an unscored
    mismatch (denom = max(len(requested), len(stops))), not an abstain."""
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant"),
            _stop("ChIJtest_p2_aaaaaaaa", primary_type="Cocktail Bar"),
        ],
    )
    assert validate.category_compliance(itinerary) == 0.5


def test_category_compliance_none_primary_type_is_mismatch() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type=None)],
    )
    assert validate.category_compliance(itinerary) == 0.0


def test_category_compliance_is_pure_function_no_db_access(monkeypatch) -> None:
    def _boom():
        raise AssertionError("category_compliance must not touch the DB")

    monkeypatch.setattr(validate, "get_conn", _boom)
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance(itinerary) == 1.0


# --- category_compliance_strict -----------------------------------------------------


def test_category_compliance_strict_abstains_when_no_requested_types() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=[]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_strict_returns_one_for_empty_stops() -> None:
    itinerary = Itinerary(constraints=UserConstraints(requested_primary_types=["omakase"]))
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_strict_exact_keyword_match() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_strict_within_family_drift_returns_zero() -> None:
    """Strict scoring distinguishes 'omakase' from 'any restaurant' where the
    loose family-level check (category_compliance) would not."""
    strict_itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Pizza Restaurant")],
    )
    loose_itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Sushi Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Pizza Restaurant")],
    )
    assert validate.category_compliance(loose_itinerary) == 1.0
    assert validate.category_compliance_strict(strict_itinerary) == 0.0


def test_category_compliance_strict_multi_slot_all_match() -> None:
    # `slot` is set explicitly here, and it matters. The scorers index
    # `requested_primary_types` by `stop.slot` rather than by position, as
    # `category_mismatched_slots` already did -- the two are the same until the
    # ladder drops a slot, after which a positional read scores a surviving
    # stop against the DROPPED slot's request. This test used to leave both
    # stops at the default slot=0, which no itinerary can actually contain
    # (`hydrate` keys by slot and drops duplicates), and it passed only because
    # the scorer was reading positions.
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase", "cocktails"]),
        stops=[
            _stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant", slot=0),
            _stop("ChIJtest_p2_aaaaaaaa", primary_type="Cocktail Bar", slot=1),
        ],
    )
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_scoring_follows_the_slot_not_the_position() -> None:
    """A two-slot request whose slot 0 was dropped by the ladder.

    The surviving bar sits correctly in slot 1. Read positionally, it was
    compared against slot 0's "restaurant" and both scorers returned 0.0 -- a
    total category failure for an itinerary `category_mismatched_slots` passes
    cleanly. The missing stop is `stop_count_satisfied`'s to report, and the
    remaining 0.5 here is the length dilution, not a category fault.
    """
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["restaurant", "bar"]),
        stops=[
            _stop(
                "ChIJtest_p2_aaaaaaaa",
                primary_type="Cocktail Bar",
                types=["bar", "cocktail_bar"],
                slot=1,
            )
        ],
    )
    assert validate.category_mismatched_slots(itinerary) == []
    assert validate.category_compliance(itinerary) == pytest.approx(0.5)
    assert validate.category_compliance_strict(itinerary) == pytest.approx(0.5)


def test_category_compliance_strict_falls_back_to_family_on_unmapped_keyword() -> None:
    """Keywords outside _STRICT_TYPE_KEYWORDS fall back to family comparison,
    so strict scoring is never worse than loose scoring for those requests."""
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["Italian Restaurant"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Restaurant")],
    )
    assert validate.category_compliance(itinerary) == 1.0
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_strict_none_primary_type_is_mismatch() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type=None)],
    )
    assert validate.category_compliance_strict(itinerary) == 0.0


def test_category_compliance_strict_keyword_lookup_is_case_insensitive() -> None:
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["OMAKASE"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance_strict(itinerary) == 1.0


def test_category_compliance_strict_primary_type_match_is_case_preserving() -> None:
    """The primary_type membership test is NOT case-insensitive -- only the
    requested-keyword lookup is."""
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="sushi restaurant")],
    )
    assert validate.category_compliance_strict(itinerary) == 0.0


def test_category_compliance_strict_is_pure_function_no_db_access(monkeypatch) -> None:
    def _boom():
        raise AssertionError("category_compliance_strict must not touch the DB")

    monkeypatch.setattr(validate, "get_conn", _boom)
    itinerary = Itinerary(
        constraints=UserConstraints(requested_primary_types=["omakase"]),
        stops=[_stop("ChIJtest_p1_aaaaaaaa", primary_type="Sushi Restaurant")],
    )
    assert validate.category_compliance_strict(itinerary) == 1.0


# --- is_rationale_aligned (per-stop helper) -----------------------------------------


def test_is_rationale_aligned_name_substring_match() -> None:
    stop = _stop(
        "ChIJtest_p1_aaaaaaaa",
        name="Lazy Bear",
        rationale="Lazy Bear is excellent",
        primary_type="American Restaurant",
    )
    assert validate.is_rationale_aligned(stop) is True


def test_is_rationale_aligned_family_keyword_match() -> None:
    stop = _stop(
        "ChIJtest_p1_aaaaaaaa",
        name="Lazy Bear",
        rationale="An intimate restaurant experience downtown",
        primary_type="American Restaurant",
    )
    assert validate.is_rationale_aligned(stop) is True


def test_is_rationale_aligned_neither_match_returns_false() -> None:
    """Placeholder-style rationale bleed: no name, no family keyword -> False."""
    stop = _stop(
        "ChIJtest_p1_aaaaaaaa",
        name="Lazy Bear",
        rationale="Walking-distance alternative for Kaiseki Yuzu",
        primary_type="American Restaurant",
    )
    assert validate.is_rationale_aligned(stop) is False


def test_is_rationale_aligned_none_primary_type_no_name_match() -> None:
    stop = _stop(
        "ChIJtest_p1_aaaaaaaa",
        name="Mystery Spot",
        rationale="A pleasant place with great vibes",
        primary_type=None,
    )
    assert validate.is_rationale_aligned(stop) is False


def test_is_rationale_aligned_empty_rationale_returns_false() -> None:
    stop = _stop(
        "ChIJtest_p1_aaaaaaaa",
        name="Lazy Bear",
        rationale="",
        primary_type="American Restaurant",
    )
    assert validate.is_rationale_aligned(stop) is False


# --- rationale_stop_alignment --------------------------------------------------------


def test_rationale_stop_alignment_returns_one_for_empty_stops() -> None:
    assert validate.rationale_stop_alignment(Itinerary()) == 1.0


def test_rationale_stop_alignment_name_substring_match() -> None:
    itinerary = Itinerary(
        stops=[
            _stop(
                "ChIJtest_p1_aaaaaaaa",
                name="Kaiseki Yuzu",
                rationale="Kaiseki Yuzu offers a tasting menu",
                primary_type="Sushi Restaurant",
            ),
        ],
    )
    assert validate.rationale_stop_alignment(itinerary) == 1.0


def test_rationale_stop_alignment_family_keyword_match() -> None:
    itinerary = Itinerary(
        stops=[
            _stop(
                "ChIJtest_p1_aaaaaaaa",
                name="Lazy Bear",
                rationale="An intimate restaurant experience",
                primary_type="American Restaurant",
            ),
        ],
    )
    assert validate.rationale_stop_alignment(itinerary) == 1.0


def test_rationale_stop_alignment_catches_placeholder_bleed() -> None:
    """Regression target: rationale text that does not describe the current
    stop must fail the scorer, even when name/family info is present on the
    stop itself. This is the shape repair.py's future substitution rationale
    must avoid producing."""
    itinerary = Itinerary(
        stops=[
            _stop(
                "ChIJtest_p1_aaaaaaaa",
                name="Lazy Bear",
                rationale="Walking-distance alternative for Kaiseki Yuzu",
                primary_type="American Restaurant",
            ),
        ],
    )
    assert validate.rationale_stop_alignment(itinerary) == 0.0


def test_rationale_stop_alignment_multi_stop_fractional() -> None:
    itinerary = Itinerary(
        stops=[
            _stop(
                "ChIJtest_p1_aaaaaaaa",
                name="Kaiseki Yuzu",
                rationale="Kaiseki Yuzu offers a tasting menu",
                primary_type="Sushi Restaurant",
            ),
            _stop(
                "ChIJtest_p2_aaaaaaaa",
                name="Lazy Bear",
                rationale="Walking-distance alternative for Kaiseki Yuzu",
                primary_type="American Restaurant",
            ),
        ],
    )
    # 1 match / 2 stops = 0.5
    assert validate.rationale_stop_alignment(itinerary) == 0.5


def test_rationale_stop_alignment_pure_function_no_db_access(monkeypatch) -> None:
    def _boom():
        raise AssertionError("rationale_stop_alignment must not touch the DB")

    monkeypatch.setattr(validate, "get_conn", _boom)
    itinerary = Itinerary(
        stops=[
            _stop(
                "ChIJtest_p1_aaaaaaaa",
                name="Kaiseki Yuzu",
                rationale="Kaiseki Yuzu omakase",
                primary_type="Sushi Restaurant",
            ),
        ],
    )
    assert validate.rationale_stop_alignment(itinerary) == 1.0


# --- CRITIQUE_THRESHOLDS --------------------------------------------------------------


def test_thresholds_are_strict_enough() -> None:
    """A failing coherence check must trip the threshold even at 0.99 --
    zero tolerance on these signals."""
    assert validate.CRITIQUE_THRESHOLDS["geographic_coherence"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["temporal_coherence"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["no_hallucinated_place_ids"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["stop_count_satisfied"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["walking_budget_respected"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["category_compliance"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["category_compliance_strict"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["rationale_stop_alignment"] == 1.0
    assert validate.CRITIQUE_THRESHOLDS["constraints_satisfied"] == 0.8


def test_refinement_minimal_edit_is_dropped() -> None:
    """Refinement scoring is out of scope until v2 has a refinement turn --
    the function, its threshold entry, and its dispatch line are all gone."""
    assert "refinement_minimal_edit" not in validate.CRITIQUE_THRESHOLDS
    assert not hasattr(validate, "refinement_minimal_edit")


# --- itinerary_violations aggregation --------------------------------------------------


def test_itinerary_violations_reports_failed_checks_in_order(monkeypatch) -> None:
    monkeypatch.setattr(validate, "no_hallucinated_place_ids", lambda i: 0.0)
    monkeypatch.setattr(validate, "stop_count_satisfied", lambda i: 0.0)
    monkeypatch.setattr(validate, "category_compliance", lambda i: 0.0)
    monkeypatch.setattr(validate, "category_compliance_strict", lambda i: 0.0)
    monkeypatch.setattr(validate, "temporal_coherence", lambda i: 0.0)
    monkeypatch.setattr(validate, "geographic_coherence", lambda i: 0.5)
    monkeypatch.setattr(validate, "walking_budget_respected", lambda i: 0.0)
    monkeypatch.setattr(validate, "constraints_satisfied", lambda i, *_a: 0.5)
    monkeypatch.setattr(validate, "rationale_stop_alignment", lambda i: 0.0)
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa")])
    assert validate.itinerary_violations(itinerary) == [
        "no_hallucinated_place_ids",
        "stop_count_satisfied",
        "category_compliance",
        "category_compliance_strict",
        "temporal_coherence",
        "geographic_coherence",
        "walking_budget_respected",
        "constraints_satisfied",
        "rationale_stop_alignment",
    ]


def test_itinerary_violations_empty_when_all_pass(monkeypatch) -> None:
    for name in (
        "no_hallucinated_place_ids",
        "stop_count_satisfied",
        "category_compliance",
        "category_compliance_strict",
        "temporal_coherence",
        "geographic_coherence",
        "walking_budget_respected",
        "constraints_satisfied",
        "rationale_stop_alignment",
    ):
        monkeypatch.setattr(validate, name, lambda i: 1.0)
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa")])
    assert validate.itinerary_violations(itinerary) == []


def test_itinerary_violations_abstain_is_not_a_violation(monkeypatch) -> None:
    """category_compliance returning None (abstain) must not appear in the
    failed list, even though every other check passes."""
    monkeypatch.setattr(validate, "no_hallucinated_place_ids", lambda i: 1.0)
    monkeypatch.setattr(validate, "stop_count_satisfied", lambda i: 1.0)
    monkeypatch.setattr(validate, "category_compliance", lambda i: None)
    monkeypatch.setattr(validate, "category_compliance_strict", lambda i: 1.0)
    monkeypatch.setattr(validate, "temporal_coherence", lambda i: 1.0)
    monkeypatch.setattr(validate, "geographic_coherence", lambda i: 1.0)
    monkeypatch.setattr(validate, "walking_budget_respected", lambda i: 1.0)
    monkeypatch.setattr(validate, "constraints_satisfied", lambda i, *_a: 1.0)
    monkeypatch.setattr(validate, "rationale_stop_alignment", lambda i: 1.0)
    itinerary = Itinerary(stops=[])
    assert validate.itinerary_violations(itinerary) == []


def test_itinerary_violations_fails_open_on_db_error(monkeypatch) -> None:
    """If a check raises (e.g. DB unreachable), itinerary_violations skips it
    rather than treating it as a violation. See the fail-open note on
    itinerary_violations for why this is a real tradeoff in v2, not a no-op."""

    def _raise(itinerary: Itinerary) -> float:
        raise RuntimeError("db down")

    monkeypatch.setattr(validate, "no_hallucinated_place_ids", _raise)
    monkeypatch.setattr(validate, "stop_count_satisfied", lambda i: 1.0)
    monkeypatch.setattr(validate, "category_compliance", lambda i: 1.0)
    monkeypatch.setattr(validate, "category_compliance_strict", lambda i: 1.0)
    monkeypatch.setattr(validate, "temporal_coherence", lambda i: 1.0)
    monkeypatch.setattr(validate, "geographic_coherence", lambda i: 1.0)
    monkeypatch.setattr(validate, "walking_budget_respected", lambda i: 1.0)
    monkeypatch.setattr(validate, "constraints_satisfied", lambda i, *_a: 1.0)
    monkeypatch.setattr(validate, "rationale_stop_alignment", lambda i: 1.0)
    itinerary = Itinerary(stops=[_stop("ChIJtest_p1_aaaaaaaa")])
    assert validate.itinerary_violations(itinerary) == []
