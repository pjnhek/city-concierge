"""The constraint relaxation ladder's ordering and safety rules.

These are pure-function tests on purpose: the rules that matter most here are
"this is NEVER relaxed" and "this is ALWAYS reported", and both are properties
of the rung list itself, not of what the database happens to return for a
given query. Testing them against real retrieval would make them dependent on
corpus contents, which is exactly how a safety rule quietly stops being tested.

The corpus-level tests ("this real over-constrained query really does come
back usable") live in tests/e2e/.
"""

from __future__ import annotations

import re

import pytest

from app.pipeline.models import SlotSpec
from app.pipeline.relax import (
    MAX_PRICE_RANK,
    RADIUS_LADDER_M,
    GeoScope,
    build_rungs,
    geo_scopes,
    query_variants,
    slot_dropped,
    soften,
)

ANCHOR = (37.7599, -122.4148)  # roughly the Mission


def _slot(**kw) -> SlotSpec:
    base = {"index": 0, "category": "restaurant", "query_text": "omakase sushi dinner"}
    return SlotSpec(**{**base, **kw})


def _steps(rung) -> list[str]:
    return [r.step for r in rung.relaxations]


# --- softening ----------------------------------------------------------------


class TestSoften:
    def test_drops_qualifiers_from_the_front(self):
        # The trailing noun is the thing being asked for; the leading words
        # are the qualifiers on it.
        assert soften("omakase sushi dinner") == ["sushi dinner", "dinner"]

    def test_stops_at_a_single_word(self):
        assert soften("dinner") == []

    def test_is_capped_so_a_long_query_does_not_dissolve(self):
        variants = soften("late night cheap standing room only natural wine bar")
        assert len(variants) == 2

    @pytest.mark.parametrize(
        ("query", "dietary"),
        [
            ("vegan omakase sushi", ["vegan"]),
            ("omakase vegan sushi dinner", ["vegan"]),
            ("halal korean barbecue dinner", ["halal"]),
            ("gluten free pasta dinner", ["gluten free"]),
            # Punctuation must not matter on EITHER side. A cross-AI review
            # found that comparing whitespace tokens meant dietary
            # "gluten-free" protected nothing in "gluten free bakery", which
            # softened to "bakery" and relaxed the one constraint the ladder
            # may never touch. The original cases all happened to tokenise
            # identically on both sides, which is why they missed it.
            ("gluten free bakery", ["gluten-free"]),
            ("gluten-free bakery", ["gluten free"]),
            ("gluten-free bakery", ["gluten-free"]),
            ("plant based dinner", ["plant-based"]),
            ("VEGAN dinner spot", ["vegan"]),
            ("vegan dinner spot", ["Vegan"]),
        ],
    )
    def test_never_drops_a_dietary_word(self, query, dietary):
        # Softening is supposed to return a vaguer match, not a wrong one.
        # "vegan ramen" softened to "ramen" is wrong, not vague, and this is
        # the one place the never-relax rule has to be enforced in free text
        # rather than by structure.
        #
        # The comparison normalises independently of the implementation, so a
        # bug in the module's own normaliser cannot make this pass. Asserting
        # on raw substrings is what let the hyphen case slip through: it made
        # "gluten-free" and "gluten free" look like different requirements.
        def concept_words(text: str) -> set[str]:
            return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if w}

        for variant in soften(query, dietary):
            for term in dietary:
                missing = concept_words(term) - concept_words(variant)
                assert not missing, f"{sorted(missing)} dropped from {variant!r}"

    def test_a_fully_protected_query_softens_to_nothing(self):
        # Nothing is safe to drop, so it stops rather than dropping a
        # protected word to satisfy the variant count.
        assert soften("vegan halal", ["vegan", "halal"]) == []

    def test_protection_survives_trailing_punctuation(self):
        assert all("vegan" in v for v in soften("cheap vegan, dinner", ["vegan"]))


# --- geographic scopes --------------------------------------------------------


class TestGeoScopes:
    def test_neighborhood_first_then_rings_then_city(self):
        scopes = geo_scopes("Mission", ANCHOR)
        assert scopes[0].neighborhood == "Mission"
        assert [s.radius_m for s in scopes[1:-1]] == list(RADIUS_LADDER_M)
        assert scopes[-1].is_city_wide

    def test_always_ends_city_wide(self):
        for neighborhood, anchor in [(None, None), ("Mission", None), (None, ANCHOR)]:
            assert geo_scopes(neighborhood, anchor)[-1].is_city_wide

    def test_no_neighborhood_and_no_anchor_has_nothing_to_widen(self):
        # Emitting a "radius" relaxation here would tell the user we widened
        # a search that was already city-wide.
        assert geo_scopes(None, None) == [GeoScope()]

    def test_rings_are_ordered_tightest_first(self):
        radii = [s.radius_m for s in geo_scopes("Mission", ANCHOR) if s.radius_m]
        assert radii == sorted(radii)


# --- rung ordering ------------------------------------------------------------


class TestRungOrder:
    def test_first_rung_relaxes_nothing(self):
        rungs = build_rungs(_slot(price_max=1), neighborhood="Mission", anchor=ANCHOR)
        assert rungs[0].relaxations == ()
        assert rungs[0].query_text == "omakase sushi dinner"
        assert rungs[0].scope.neighborhood == "Mission"
        assert rungs[0].price_max == 1

    def test_steps_appear_in_ladder_order(self):
        rungs = build_rungs(_slot(price_max=1), neighborhood="Mission", anchor=ANCHOR)
        first_seen: list[str] = []
        for rung in rungs:
            for step in _steps(rung):
                if step not in first_seen:
                    first_seen.append(step)
        assert first_seen == ["radius", "specificity", "price"]

    def test_relaxations_accumulate_and_never_un_apply(self):
        # A rung that widened the radius AND softened the query has to say
        # both: by the time it wins, the user has accepted both.
        rungs = build_rungs(_slot(price_max=1), neighborhood="Mission", anchor=ANCHOR)
        seen: set[str] = set()
        for rung in rungs:
            steps = set(_steps(rung))
            assert seen <= steps, f"a relaxation was dropped: {seen - steps}"
            seen = steps

    def test_radius_is_reported_once_however_many_rings_it_walked(self):
        # Widening the ring three times is still one thing the user gave up.
        rungs = build_rungs(_slot(), neighborhood="Mission", anchor=ANCHOR)
        for rung in rungs:
            assert _steps(rung).count("radius") <= 1

    def test_the_last_radius_rung_is_city_wide(self):
        rungs = build_rungs(_slot(), neighborhood="Mission", anchor=ANCHOR)
        widened = [r for r in rungs if "radius" in _steps(r)]
        assert widened[-1].scope.is_city_wide

    def test_specificity_only_fires_after_the_radius_is_exhausted(self):
        rungs = build_rungs(_slot(), neighborhood="Mission", anchor=ANCHOR)
        for rung in rungs:
            if "specificity" in _steps(rung):
                assert rung.scope.is_city_wide

    def test_a_slot_with_nothing_to_widen_skips_straight_to_specificity(self):
        rungs = build_rungs(_slot(), neighborhood=None, anchor=None)
        assert all("radius" not in _steps(r) for r in rungs)
        assert any("specificity" in _steps(r) for r in rungs)


# --- price: one level, never more ---------------------------------------------


class TestPriceRelaxation:
    def test_price_is_raised_by_exactly_one_level(self):
        rungs = build_rungs(_slot(price_max=1), neighborhood=None, anchor=None)
        priced = [r for r in rungs if "price" in _steps(r)]
        assert {r.price_max for r in priced} == {2}

    @pytest.mark.parametrize("start", [0, 1, 2, 3])
    def test_never_more_than_one_level_from_any_start(self, start):
        rungs = build_rungs(_slot(price_max=start), neighborhood="Mission", anchor=ANCHOR)
        assert max(r.price_max for r in rungs) == start + 1

    def test_no_price_rung_when_the_user_set_no_budget(self):
        # There is nothing to relax, and inventing a budget to raise would be
        # a caveat about a constraint the user never expressed.
        rungs = build_rungs(_slot(price_max=None), neighborhood=None, anchor=None)
        assert all("price" not in _steps(r) for r in rungs)
        assert all(r.price_max is None for r in rungs)

    def test_no_price_rung_at_the_top_of_the_scale(self):
        rungs = build_rungs(_slot(price_max=MAX_PRICE_RANK), neighborhood=None, anchor=None)
        assert all("price" not in _steps(r) for r in rungs)

    def test_price_is_the_last_step_before_dropping_the_slot(self):
        rungs = build_rungs(_slot(price_max=1), neighborhood="Mission", anchor=ANCHOR)
        assert "price" in _steps(rungs[-1])


# --- what the ladder must never touch -----------------------------------------


class TestNeverRelaxed:
    def test_dietary_survives_every_rung(self):
        slot = _slot(query_text="vegan omakase sushi dinner", dietary=["vegan"], price_max=1)
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        for rung in rungs:
            assert "vegan" in rung.query_text.lower()

    def test_no_rung_can_express_relaxing_hours_or_status(self):
        # Structural, not behavioral: a Rung has no field for opening hours or
        # business_status, so there is no code path that could widen them. If
        # someone adds one, this test is the thing that should stop them.
        slot = _slot(price_max=1)
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        fields = set(vars(rungs[0]))
        assert fields == {"query_text", "scope", "price_max", "relaxations"}

    def test_the_step_vocabulary_is_closed(self):
        # `Relaxation.step` is a Literal, so a step invented for a constraint
        # that must never be relaxed fails validation rather than reaching a
        # user. This asserts the ladder only ever emits the four legal ones.
        slot = _slot(price_max=1, dietary=["vegan"])
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        emitted = {r.step for rung in rungs for r in rung.relaxations}
        assert emitted <= {"radius", "specificity", "price"}
        assert slot_dropped(slot).step == "slot_dropped"


# --- every relaxation is user-facing ------------------------------------------


class TestRelaxationsAreReportable:
    def test_every_relaxation_carries_its_slot(self):
        slot = _slot(index=2, price_max=1)
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        for rung in rungs:
            for relaxation in rung.relaxations:
                assert relaxation.slot == 2

    def test_every_relaxation_has_prose_a_user_could_read(self):
        # A relaxation that works but is not reported is the exact bug this
        # whole ladder exists to prevent, and an empty or code-shaped detail
        # is the same bug wearing a disguise.
        slot = _slot(price_max=1)
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        details = [r.detail for rung in rungs for r in rung.relaxations]
        assert details
        for detail in details:
            assert len(detail) > 15
            assert " " in detail.strip()
            assert detail[0].islower() or detail[0].isupper()

    def test_the_radius_detail_names_the_neighborhood_left_behind(self):
        rungs = build_rungs(_slot(), neighborhood="Bayview", anchor=ANCHOR)
        radius_details = [
            r.detail for rung in rungs for r in rung.relaxations if r.step == "radius"
        ]
        assert all("Bayview" in d for d in radius_details)

    def test_the_specificity_detail_names_both_queries(self):
        rungs = build_rungs(_slot(), neighborhood=None, anchor=None)
        details = [
            r.detail for rung in rungs for r in rung.relaxations if r.step == "specificity"
        ]
        assert any("omakase sushi dinner" in d and "sushi dinner" in d for d in details)

    def test_the_price_detail_names_both_levels(self):
        rungs = build_rungs(_slot(price_max=1), neighborhood=None, anchor=None)
        detail = next(
            r.detail for rung in rungs for r in rung.relaxations if r.step == "price"
        )
        assert "$" in detail and "$$" in detail

    def test_dropping_a_slot_explains_itself_rather_than_going_quiet(self):
        dropped = slot_dropped(_slot())
        assert dropped.step == "slot_dropped"
        assert "omakase sushi dinner" in dropped.detail
        assert len(dropped.detail) > 30


# --- query variants feed the single batched embedding call --------------------


class TestQueryVariants:
    def test_base_query_comes_first(self):
        assert query_variants(_slot())[0] == "omakase sushi dinner"

    def test_variants_cover_every_rung_the_ladder_can_reach(self):
        # The ladder must never need a query the batch did not embed, or it
        # pays for a second OpenAI round-trip mid-retrieval.
        slot = _slot(price_max=1)
        prepared = set(query_variants(slot))
        rungs = build_rungs(slot, neighborhood="Mission", anchor=ANCHOR)
        assert {r.query_text for r in rungs} <= prepared

    def test_variants_are_distinct(self):
        variants = query_variants(_slot())
        assert len(variants) == len(set(variants))
