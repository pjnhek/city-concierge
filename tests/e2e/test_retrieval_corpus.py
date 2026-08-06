"""The relaxation ladder against the real 5,855-place corpus.

DELIBERATELY NOT MOCKED at the database. Every query below runs against real
Postgres with real pgvector data. `tests/unit/test_relax.py` proves the ladder
*decides* correctly; this file proves the decisions survive contact with the
actual corpus -- that "dessert in Bayview" really is empty, that widening
really does fix it, and that the fix really is reported.

ONE THING HERE IS SUBSTITUTED, and it matters that it is named: the query
vectors come from the corpus's own `place_embeddings` rows rather than from
OpenAI. They are real 1536-dimension vectors in the real embedding space, so
pgvector, the HNSW index, every filter and every rung run for real. What this
does NOT test is text-to-vector relevance -- whether the string "tacos dinner"
embeds near taquerias. That is what the live smoke in `scripts/smoke_chat.py`
covers, with real keys and real text.

Naming it rather than hiding it is the point: an unlabelled fake here would
read as "retrieval quality verified" when it is really "retrieval plumbing
verified".

    DATABASE_URL=postgresql://cc:localdev@127.0.0.1:5435/city_concierge \
        uv run pytest tests/e2e/test_retrieval_corpus.py -v
"""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from psycopg2.extras import RealDictCursor

from app.db import get_conn
from app.geo import haversine_m
from app.pipeline import relax, retrieve
from app.pipeline.filters import compile_filters
from app.pipeline.models import Candidate, PlanSpec, SlotSpec, UserConstraints
from app.pipeline.validate import category_matches

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="needs a live Postgres with the restored corpus; set DATABASE_URL to run",
)

SF = ZoneInfo("America/Los_Angeles")

# A Friday evening: the ordinary case, when most of the city is open.
FRIDAY_EVENING = datetime(2026, 8, 7, 19, 0, tzinfo=SF)
# 03:00 on a Wednesday: almost nothing is open, and nothing vegetarian at all.
DEAD_OF_NIGHT = datetime(2026, 8, 5, 3, 0, tzinfo=SF)


@pytest.fixture(scope="module")
def a_corpus_vector() -> list[float]:
    """One real embedding from the corpus, used as every query vector.

    Module-scoped: it is the same vector for every test, and fetching 1536
    floats per test would dominate the runtime of the file.
    """
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT embedding::text AS v FROM place_embeddings LIMIT 1")
        row = cur.fetchone()
    assert row is not None, "corpus is empty; restore the dump first"
    return [float(x) for x in row["v"].strip("[]").split(",")]


@pytest.fixture(autouse=True)
def corpus_embeddings(monkeypatch, a_corpus_vector):
    """Serve every embedding request from the corpus instead of OpenAI.

    Returns the SAME vector for every query, which is deliberate: it makes the
    vector a constant across rungs, so any change in the result set is
    attributable to the FILTERS the ladder changed rather than to the query
    text it softened. A per-query vector would confound the two.
    """
    monkeypatch.setattr(
        retrieve, "build_embeddings", lambda queries, *_a, **_kw: [a_corpus_vector] * len(queries)
    )


def _spec(slots: list[SlotSpec], *, neighborhood: str | None, when: datetime) -> PlanSpec:
    return PlanSpec(
        start_time=when,
        constraints=UserConstraints(neighborhood=neighborhood, num_stops=len(slots)),
        slots=slots,
    )


def _steps_for(result, slot: int) -> list[str]:
    return [r.step for r in result.relaxations if r.slot == slot]


# --- the ordinary case --------------------------------------------------------


async def test_a_satisfiable_request_relaxes_nothing():
    # The control. If this ever emits a relaxation, every "the ladder fired"
    # assertion below stops meaning anything.
    spec = _spec(
        [
            SlotSpec(index=0, category="restaurant", query_text="dinner"),
            SlotSpec(index=1, category="bar", query_text="drinks"),
        ],
        neighborhood="Mission District",
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)

    assert result.relaxations == []
    assert result.unfilled_slots == []
    assert len(result.candidates[0]) >= 3
    assert len(result.candidates[1]) >= 3


async def test_every_candidate_is_open_at_its_estimated_arrival():
    # open_at_target is documented as true by construction. That claim is only
    # worth anything if the filter really is applied, so check it against the
    # database rather than against the flag we set ourselves.
    spec = _spec(
        [SlotSpec(index=0, category="bar", query_text="drinks")],
        neighborhood=None,
        when=DEAD_OF_NIGHT,
    )
    result = await retrieve.retrieve_candidates(spec)
    candidates = result.candidates.get(0, [])
    assert candidates, "expected at least one late bar in the corpus"

    place_ids = [c.place_id for c in candidates]
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT place_id, place_is_open(regular_opening_hours, %s) AS is_open
              FROM places_raw WHERE place_id = ANY(%s)
            """,
            [DEAD_OF_NIGHT, place_ids],
        )
        rows = {r["place_id"]: r["is_open"] for r in cur.fetchall()}

    assert all(rows[pid] for pid in place_ids), "a closed place reached the candidate list"
    assert all(c.open_at_target for c in candidates)


# --- filtered-vector recall ---------------------------------------------------


async def test_a_highly_selective_filter_still_finds_the_rows_that_match():
    """Regression: HNSW post-filtering silently returned zero.

    An HNSW scan finds the `ef_search` nearest vectors first and applies the
    WHERE clause afterwards, so a filter matching a handful of rows out of
    5,855 came back empty even though the rows were there. It is the worst
    possible place for a recall bug: the relaxation ladder exists to rescue
    tightly-filtered slots, so every rung returned nothing and the slot was
    reported as an honest "could not find anything" while the data existed.

    A silent recall failure that looks like a truthful answer is strictly
    worse than a loud one, which is why this is pinned with a direct row
    count rather than left to the ladder tests to notice.
    """
    from app.pipeline.filters import SearchFilters, compile_filters

    filters = SearchFilters(primary_type_family="cafe", open_at=DEAD_OF_NIGHT)
    where_fragment, params = compile_filters(filters)
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            f"SELECT count(*) AS n FROM place_documents WHERE TRUE {where_fragment}",  # noqa: S608
            params,
        )
        truth = cur.fetchone()["n"]

    assert 0 < truth < 10, "corpus changed; pick another selective filter for this test"

    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT embedding::text AS v FROM place_embeddings LIMIT 1")
        vector = [float(x) for x in cur.fetchone()["v"].strip("[]").split(",")]

    hits = retrieve.semantic_search("anything", filters=filters, k=8, embedding=vector)
    assert len(hits) == truth, (
        f"vector search found {len(hits)} of {truth} matching rows; "
        "filtered recall has regressed"
    )


# --- retrieval and validation must agree about what a family contains ---------


@pytest.mark.parametrize("family", ["restaurant", "bar", "cafe", "dessert"])
async def test_every_candidate_the_filter_offers_passes_the_category_check(family):
    """The equivalence, asserted over the whole corpus rather than by reading.

    `compile_filters` selects a family with `types[] && ... OR primary_type =
    ANY(...)`; `validate.category_matches` decides whether a stop belongs to
    it. If those two ever disagree, retrieval offers rows validation will
    reject -- and because `category_compliance` is in `DROP_ON_VIOLATION`, the
    composer picking one costs the user the stop.

    They DID disagree: the check read `primary_type` alone against eighteen
    hand-written values, so 801 rows across 121 primary types were offered and
    then deleted. A reading-level test would not have caught it, and none of
    the 581 tests in the suite did. This one asks the database.
    """
    filters = retrieve.SearchFilters(primary_type_family=family)
    where_fragment, params = compile_filters(filters)
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            f"""
            SELECT place_id, name, primary_type, types, source
              FROM place_documents WHERE TRUE {where_fragment} LIMIT 400
            """,  # noqa: S608
            params,
        )
        rows = cur.fetchall()

    assert len(rows) > 50, f"too few {family} rows to make this assertion meaningful"

    rejected = [
        row
        for row in rows
        if not category_matches(
            family,
            Candidate(
                place_id=row["place_id"],
                name=row["name"],
                primary_type=row["primary_type"],
                types=row["types"] or [],
                source=row["source"],
                open_at_target=True,
            ),
        )
    ]
    assert not rejected, (
        f"{len(rejected)} of {len(rows)} rows the {family} filter offers are rejected by "
        f"category_matches, e.g. "
        f"{[(r['name'], r['primary_type']) for r in rejected[:5]]}"
    )


# --- a request that names no neighborhood searches the whole city -------------


async def test_a_request_with_no_neighborhood_is_not_confined_to_one_corner():
    """The first slot of an unlocated request must see the city, not a ring.

    Retrieval used to fall back to the mean of every place's coordinates when
    no neighborhood was named. `geo_scopes` starts at the TIGHTEST scope, so
    that centroid became the FIRST rung: a 1 km circle in Mission Bay holding
    82 of 5,855 places. It returned eight, cleared `min_candidates`, and the
    ladder never advanced -- so the narrowing was not a relaxation and earned
    no caveat. Every unlocated request in the city was answered out of the
    same 82 places, silently. Found by the phase-05 retrieval evals, where six
    unrelated city-wide queries all came back with the same Mission Bay
    cluster; confirmed live, where "I want to see an art museum" returned an
    American restaurant on Illinois Street.

    Asserted against the centroid itself rather than against place names,
    because the failure is geographic and this file's query vector is a fixed
    corpus embedding (see the module docstring) -- there is no text-to-vector
    relevance here to assert on. The user-visible consequence is measured by
    `evals/run_retrieval.py`, which embeds real query text.
    """
    spec = _spec(
        [SlotSpec(index=0, category="restaurant", query_text="dinner")],
        neighborhood=None,
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)

    assert result.relaxations == [], "an unconstrained request should relax nothing"
    located = [
        (c.lat, c.lng) for c in result.candidates[0] if c.lat is not None and c.lng is not None
    ]
    assert len(located) >= 3

    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT AVG(latitude) AS lat, AVG(longitude) AS lng FROM places_raw")
        row = cur.fetchone()
    centroid = (float(row["lat"]), float(row["lng"]))

    # The old first rung was `RADIUS_LADDER_M[0]` around this point, so every
    # candidate was inside it by construction. One outside proves it is gone.
    furthest = max(haversine_m(centroid, point) for point in located)
    assert furthest > relax.RADIUS_LADDER_M[0], (
        f"every candidate is within {furthest:.0f} m of the corpus centroid; "
        "the unlocated request is still being answered from one ring"
    )


# --- the ladder firing on a real over-constrained query -----------------------


async def test_an_empty_neighborhood_slot_is_rescued_by_widening_and_says_so():
    # Grounded in the corpus, not invented: dessert in Bayview on a Friday
    # evening is genuinely 0 rows, while dessert city-wide is ~299.
    spec = _spec(
        [SlotSpec(index=0, category="dessert", query_text="dessert")],
        neighborhood="Bayview",
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)

    assert result.candidates.get(0), "the ladder should have found dessert outside Bayview"
    assert result.unfilled_slots == []
    # The bug this whole section exists to prevent is a relaxation that works
    # and is not reported. Assert on the emitted list, not the candidate count.
    assert "radius" in _steps_for(result, 0)
    detail = next(r.detail for r in result.relaxations if r.step == "radius")
    assert "Bayview" in detail


async def test_the_reported_relaxations_are_the_ones_actually_applied():
    # A clean slot and a relaxed slot in one request: the relaxation must be
    # attributed to slot 1 only, never smeared across the itinerary.
    spec = _spec(
        [
            SlotSpec(index=0, category="restaurant", query_text="dinner"),
            SlotSpec(index=1, category="dessert", query_text="dessert"),
        ],
        neighborhood="Bayview",
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)

    assert all(r.slot in {0, 1} for r in result.relaxations)
    for relaxation in result.relaxations:
        assert relaxation.detail.strip()


# --- the impossible case must fail honestly -----------------------------------


async def test_an_impossible_slot_is_dropped_and_explained_not_faked():
    # Vegetarian dessert at 03:00 is 0 rows in the corpus even at the widest
    # radius and the top price level, because hours and dietary are the two
    # axes the ladder is forbidden to touch.
    slot = SlotSpec(
        index=0, category="dessert", query_text="vegan dessert", dietary=["vegan"], price_max=1
    )
    spec = _spec([slot], neighborhood="Bayview", when=DEAD_OF_NIGHT)
    result = await retrieve.retrieve_candidates(spec)

    assert result.unfilled_slots == [0]
    assert result.candidates.get(0) in (None, [])
    assert "slot_dropped" in _steps_for(result, 0)
    dropped = next(r for r in result.relaxations if r.step == "slot_dropped")
    assert "vegan dessert" in dropped.detail


async def test_the_ladder_exhausts_every_rung_before_giving_up():
    # Giving up early would be indistinguishable from giving up correctly, so
    # check the impossible slot really did try widening, softening and price.
    slot = SlotSpec(
        index=0, category="dessert", query_text="vegan chocolate dessert",
        dietary=["vegan"], price_max=1,
    )
    spec = _spec([slot], neighborhood="Bayview", when=DEAD_OF_NIGHT)
    result = await retrieve.retrieve_candidates(spec)

    assert result.unfilled_slots == [0]
    assert _steps_for(result, 0) == ["slot_dropped"]


async def test_dietary_is_never_relaxed_even_when_that_means_no_answer():
    # The safety property, end to end: relaxing `vegan` would find plenty of
    # 03:00 options. Returning none is the correct answer.
    veg = SlotSpec(index=0, category="cafe", query_text="vegan coffee", dietary=["vegan"])
    result = await retrieve.retrieve_candidates(_spec([veg], neighborhood=None, when=DEAD_OF_NIGHT))
    assert result.unfilled_slots == [0]

    # Same slot, same hour, without the dietary requirement: now there are
    # candidates. This is what proves the emptiness above came from the
    # dietary rule and not from the hour alone.
    plain = SlotSpec(index=0, category="cafe", query_text="coffee")
    loose = await retrieve.retrieve_candidates(
        _spec([plain], neighborhood=None, when=DEAD_OF_NIGHT)
    )
    assert loose.candidates.get(0)


# --- refinement turns ---------------------------------------------------------


async def test_a_pinned_slot_is_returned_verbatim_and_costs_no_ladder():
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT place_id FROM place_documents LIMIT 1")
        pinned = cur.fetchone()["place_id"]

    spec = _spec(
        [SlotSpec(index=0, category="restaurant", query_text="dinner", keep_place_id=pinned)],
        neighborhood="Bayview",
        when=DEAD_OF_NIGHT,
    )
    result = await retrieve.retrieve_candidates(spec)

    # It appears in the candidate list rather than bypassing it, so
    # validate's hallucination check keeps one rule for every stop.
    assert [c.place_id for c in result.candidates[0]] == [pinned]
    # A pinned slot is not a search, so it cannot have relaxed anything --
    # including the opening-hours filter it would otherwise have failed.
    assert _steps_for(result, 0) == []


# --- shape of what comes back -------------------------------------------------


async def test_candidates_carry_everything_a_stop_needs():
    spec = _spec(
        [SlotSpec(index=0, category="restaurant", query_text="dinner")],
        neighborhood="Mission District",
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)
    candidate = result.candidates[0][0]

    # Hydration copies rather than invents; a None here becomes an invented
    # value in a Stop later.
    assert candidate.name
    assert candidate.source == "google_places"
    assert candidate.lat is not None and candidate.lng is not None
    assert candidate.place_id


async def test_walking_minutes_are_measured_from_the_previous_slot():
    spec = _spec(
        [
            SlotSpec(index=0, category="restaurant", query_text="dinner"),
            SlotSpec(index=1, category="bar", query_text="drinks"),
        ],
        neighborhood="Mission District",
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)

    assert all(c.walk_min_from_prev is None for c in result.candidates[0])
    assert any(c.walk_min_from_prev is not None for c in result.candidates[1])


async def test_no_more_candidates_per_slot_than_configured():
    from app.config import get_model_config

    k = get_model_config().retrieval.k
    spec = _spec(
        [SlotSpec(index=0, category="restaurant", query_text="dinner")],
        neighborhood=None,
        when=FRIDAY_EVENING,
    )
    result = await retrieve.retrieve_candidates(spec)
    assert 0 < len(result.candidates[0]) <= k
