"""Retrieval stage: vector + geo search over place_documents.

Ported from v1 `app/tools/retrieval.py`. In v1 these were LangChain agent
tools an LLM called mid-conversation; v2 has no LLM in the retrieval loop, so
they are called directly as pipeline stage functions (semantic_search and
nearby run per stop, in parallel). Reuses build_embedding() from
app.pipeline.embed so the OpenAI embedding code stays in one place.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from psycopg2.extras import RealDictCursor
from pydantic import BaseModel

from app.config import get_model_config, get_settings
from app.db import get_conn
from app.geo import WALKING_SPEED_M_PER_MIN, walking_time_min
from app.pipeline.embed import build_embedding, build_embeddings, vector_to_pg
from app.pipeline.filters import (
    SearchFilters,
    compile_filters,
    family_for_request,
    haversine_sql,
)
from app.pipeline.models import (
    Candidate,
    PlanSpec,
    Relaxation,
    RetrievalResult,
    SlotSpec,
    default_duration_for,
    price_level_to_rank,
)
from app.pipeline.relax import (
    Rung,
    build_rungs,
    normalise_terms,
    query_variants,
    slot_dropped,
)

# `nearby` measures each candidate against the anchor row from its CTE. The
# arithmetic is shared with `compile_filters`' radius clause so the two cannot
# disagree about what "within 1 km" means. Column names only, no user input.
_ANCHOR_DISTANCE_SQL = haversine_sql("pd.latitude", "pd.longitude", "a.latitude", "a.longitude")

# v2's slimmed schema keeps a single embedding table (v1's place_embeddings_v2,
# renamed) and drops v1's older place_embeddings table plus its place_documents
# view. The allowlist stays a frozenset rather than a bare equality check so a
# future second embedding generation is a one-line addition here, not a
# rethink of how the table name gets validated before it's f-strung into SQL.
ALLOWED_EMBEDDING_TABLES: frozenset[str] = frozenset({"place_embeddings"})

# Maps each entry in ALLOWED_EMBEDDING_TABLES to the view that joins that
# embedding table. The contract test in tests/unit/test_retrieve.py enforces
# that this dict's keys match the allowlist exactly.
_VIEW_FOR_TABLE: dict[str, str] = {"place_embeddings": "place_documents"}


# Bump this if recall regresses on tightly-filtered queries: semantic_search
# will retrieve k * _OVERFETCH_FACTOR rows from HNSW and let the WHERE clauses
# filter inside the over-fetched set. Default 1 = no over-fetch.
_OVERFETCH_FACTOR: int = 1


class PlaceHit(BaseModel):
    place_id: str
    name: str
    primary_type: str | None = None
    formatted_address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    rating: float | None = None
    price_level: str | None = None  # Google v1 enum, e.g. 'PRICE_LEVEL_MODERATE'
    business_status: str | None = None
    source: str
    similarity: float
    snippet: str | None = None
    # Projected by every query, not just get_details. `validate.category_matches`
    # asks the same question `compile_filters` compiles to SQL -- "does this row
    # belong to the requested family" -- and that question is over BOTH columns.
    # Reading only `primary_type` made validation reject 801 of the corpus's
    # rows across 121 types that retrieval had deliberately offered.
    types: list[str] = []
    # `nearby()` projects this; semantic_search and get_details do not. Default
    # None keeps both call paths compatible without forcing a separate model.
    dist_m: float | None = None


class PlaceDetails(PlaceHit):
    user_rating_count: int | None = None
    website_uri: str | None = None
    maps_uri: str | None = None
    editorial_summary: str | None = None
    regular_opening_hours: dict = {}


def _view_name() -> str:
    """Resolve the configured embedding table to its joined view, or raise.

    v2's RetrievalConfig has no field-level validator (unlike v1's Settings,
    which checked EMBEDDING_TABLE against ALLOWED_EMBEDDING_TABLES at load
    time), so this check is what stands between a misconfigured
    EMBEDDING_TABLE and an f-string interpolated straight into SQL below.
    """
    table = get_model_config().retrieval.embedding_table
    if table not in ALLOWED_EMBEDDING_TABLES:
        raise ValueError(
            f"retrieval.embedding_table must be one of "
            f"{sorted(ALLOWED_EMBEDDING_TABLES)}; got {table!r}."
        )
    return _VIEW_FOR_TABLE[table]


def _execute(sql: str, params: list) -> list[dict]:
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


# An HNSW index scan finds the `ef_search` nearest vectors FIRST and only then
# applies the WHERE clause, so a selective filter can come back empty while
# matching rows plainly exist: "cafes open at 03:00" is 2 rows out of 5,855,
# and none of them are among the 40 nearest to an arbitrary query vector.
#
# That failure mode lands exactly where it does the most damage. The
# relaxation ladder exists to rescue tightly-filtered slots, and this would
# have made every rung return nothing, so the slot would be reported as an
# honest "could not find anything" while the data was there all along --
# a silent recall failure wearing the costume of a truthful answer.
#
# Iterative scan (pgvector >= 0.8) keeps walking the graph until enough rows
# survive the filter. `max_scan_tuples` bounds the damage on a big table; at
# 20,000 against a 5,855-row corpus it means full recall here, and it stays
# the right knob if the corpus grows past it. `strict_order` keeps results in
# true distance order, which costs little at this size and means the
# candidate list the composer sees is genuinely the closest N.
#
# SET LOCAL is scoped to the transaction `get_conn` is already inside, so this
# cannot leak into another borrower of the same pooled connection.
_HNSW_SCAN_SETTINGS: tuple[tuple[str, str], ...] = (
    ("hnsw.iterative_scan", "strict_order"),
    ("hnsw.max_scan_tuples", "20000"),
)


def _execute_vector(sql: str, params: list) -> list[dict]:
    """Run a vector-ordered query with filter-aware index settings."""
    with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        for name, value in _HNSW_SCAN_SETTINGS:
            # Constants defined above, never user input; SET LOCAL takes no
            # bind parameters.
            cur.execute(f"SET LOCAL {name} = {value}")  # noqa: S608
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def semantic_search(
    query: str,
    filters: SearchFilters | None = None,
    k: int = 10,
    embedding: list[float] | None = None,
) -> list[PlaceHit]:
    """Vector similarity over place_documents with optional structured filters.

    `embedding` lets a caller supply a vector it already has.
    `retrieve_candidates` embeds every slot's query — and every softened
    variant the ladder might need — in one batched call, then walks the ladder
    without touching OpenAI again. Left as None, this embeds `query` itself,
    which is what a one-off caller wants.
    """
    model_config = get_model_config()
    settings = get_settings()
    filters = filters or SearchFilters()
    where_fragment, filter_params = compile_filters(filters)
    if embedding is None:
        embedding = build_embedding(
            query,
            embedding_model=model_config.embedding.model,
            openai_api_key=settings.openai_api_key,
        )
    vector_literal = vector_to_pg(embedding)
    view = _view_name()  # validated against ALLOWED_EMBEDDING_TABLES above — safe to f-string

    sql = f"""
        SELECT
            place_id, name, primary_type, types, formatted_address,
            latitude, longitude, rating, price_level, business_status,
            source,
            1 - (embedding <=> %s::vector) AS similarity,
            LEFT(embedding_text, 400) AS snippet
        FROM {view}
        WHERE embedding_model = %s
        {where_fragment}
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """  # noqa: S608

    params = [
        vector_literal,
        model_config.embedding.model,
        *filter_params,
        vector_literal,
        k * _OVERFETCH_FACTOR,
    ]
    rows = _execute_vector(sql, params)
    return [PlaceHit(**row) for row in rows[:k]]


def nearby(
    place_id: str,
    radius_m: int = 800,
    filters: SearchFilters | None = None,
    k: int = 10,
) -> list[PlaceHit]:
    """Geographic 'within radius_m' search around an anchor place.

    Anchor coords come from places_raw directly to skip the embedding JOIN.
    The neighbor SELECT does not project the embedding column — we don't need
    1536-dim vectors in the result payload.
    """
    filters = filters or SearchFilters()
    where_fragment, filter_params = compile_filters(filters)
    view = _view_name()  # validated against ALLOWED_EMBEDDING_TABLES above — safe to f-string

    sql = f"""
        WITH anchor AS (
            SELECT latitude, longitude
            FROM places_raw
            WHERE place_id = %s
            LIMIT 1
        ),
        candidates AS (
            SELECT
                pd.place_id, pd.name, pd.primary_type, pd.types, pd.formatted_address,
                pd.latitude, pd.longitude, pd.rating, pd.price_level,
                pd.business_status, pd.source,
                LEFT(pd.embedding_text, 400) AS snippet,
                {_ANCHOR_DISTANCE_SQL} AS dist_m
            FROM {view} pd, anchor a
            WHERE pd.place_id <> %s
            {where_fragment}
        )
        SELECT
            place_id, name, primary_type, types, formatted_address,
            latitude, longitude, rating, price_level, business_status,
            source,
            0.0 AS similarity,
            snippet,
            dist_m
        FROM candidates
        WHERE dist_m <= %s
        ORDER BY dist_m ASC
        LIMIT %s
    """  # noqa: S608

    params = [place_id, place_id, *filter_params, radius_m, k]
    rows = _execute(sql, params)
    return [PlaceHit(**row) for row in rows]


def get_details(place_id: str) -> PlaceDetails | None:
    view = _view_name()  # validated against ALLOWED_EMBEDDING_TABLES above — safe to f-string
    sql = f"""
        SELECT
            place_id, name, primary_type, types, formatted_address,
            latitude, longitude, rating, user_rating_count, price_level,
            business_status, website_uri, maps_uri, editorial_summary,
            regular_opening_hours, source,
            LEFT(embedding_text, 800) AS snippet,
            0.0 AS similarity
        FROM {view}
        WHERE place_id = %s
        LIMIT 1
    """  # noqa: S608
    rows = _execute(sql, [place_id])
    if not rows:
        return None
    return PlaceDetails(**rows[0])


def get_details_many(place_ids: list[str]) -> dict[str, PlaceDetails]:
    """Batched get_details: one SQL round-trip for the whole list, returning
    a {place_id: PlaceDetails} dict. Missing place_ids are simply absent from
    the result; callers filter or handle accordingly."""
    if not place_ids:
        return {}
    view = _view_name()  # validated against ALLOWED_EMBEDDING_TABLES above — safe to f-string
    sql = f"""
        SELECT
            place_id, name, primary_type, types, formatted_address,
            latitude, longitude, rating, user_rating_count, price_level,
            business_status, website_uri, maps_uri, editorial_summary,
            regular_opening_hours, source,
            LEFT(embedding_text, 800) AS snippet,
            0.0 AS similarity
        FROM {view}
        WHERE place_id = ANY(%s)
    """  # noqa: S608
    rows = _execute(sql, [place_ids])
    return {row["place_id"]: PlaceDetails(**row) for row in rows}


# ---------------------------------------------------------------------------
# Phase 04: the retrieval stage.
#
# Composes the primitives above; it does not replace them. Two deviations from
# `04-pipeline-backend.md`, both logged in PROGRESS.md:
#
#   * The spec anchors slot n on "slot n-1's top candidate" while also saying
#     all slots run concurrently. Those cannot both hold — chaining n on n-1
#     serialises the whole fan-out. Slots 1..n anchor on SLOT 0 instead, which
#     keeps them concurrent in one wave and also keeps the itinerary compact
#     rather than letting it drift across the city one hop at a time.
#   * Slots n>0 use `semantic_search` with a radius filter rather than
#     `nearby`. `nearby` orders by distance alone, so "dessert near dinner"
#     returns the closest dessert place rather than the best one within
#     walking distance. The radius filter gets the geography; the vector gets
#     the relevance. `nearby` stays exported and tested for `repair`, which
#     genuinely does want nearest-first.
# ---------------------------------------------------------------------------

def neighborhood_center(neighborhood: str) -> tuple[float, float] | None:
    """Centroid of the places in a neighborhood, or None if it matches nothing.

    Reuses `compile_filters`' neighborhood clause (exact column match, falling
    back to a formatted_address match) so the ring the ladder widens into is
    centred on the same set of places the un-relaxed filter would have found.
    The quality floors are dropped for this one query: a centroid should be
    the geographic centre of the neighborhood, not of its well-reviewed half.
    """
    where_fragment, params = compile_filters(
        SearchFilters(
            neighborhood=neighborhood, min_user_rating_count=None, business_status=None
        )
    )
    sql = f"""
        SELECT AVG(latitude) AS lat, AVG(longitude) AS lng, COUNT(*) AS n
        FROM place_documents
        WHERE latitude IS NOT NULL AND longitude IS NOT NULL
        {where_fragment}
    """  # noqa: S608
    rows = _execute(sql, params)
    if not rows or not rows[0]["n"] or rows[0]["lat"] is None:
        return None
    return (float(rows[0]["lat"]), float(rows[0]["lng"]))


# Terms that bind the one dietary column places_raw has, `serves_vegetarian`.
# Public alongside ENFORCEABLE_DIETARY below: the offline eval's reference
# sets have to reproduce the same structural gate retrieval applied, and a
# second hand-written copy of this list is how the two would drift.
VEGETARIAN_TERMS: frozenset[str] = frozenset(
    {"vegan", "vegetarian", "plant-based", "plant based"}
)

# Terms the schema can actually GUARANTEE. Only vegetarian: it is exactly what
# the column means.
#
# "vegan" is deliberately NOT in here even though it binds the same filter.
# `serves_vegetarian` is necessary but nowhere near sufficient for vegan -- a
# vegetarian bakery uses butter and eggs, and a live smoke run returned a
# pizza and shawarma shop for "vegan dessert" precisely because it does serve
# vegetarian food. Binding the filter narrows correctly; claiming the result
# is vegan would be a promise the data cannot keep, so vegan still earns a
# caveat. Dietary requirements are a safety issue, and "probably fine" is not
# an answer to one.
ENFORCEABLE_DIETARY: frozenset[str] = frozenset({"vegetarian"})


def unenforceable_dietary(slots: list[SlotSpec]) -> list[str]:
    """Dietary terms the schema cannot filter on. The caller must say so.

    Deduped on the NORMALISED form, not the raw string. Each of these becomes
    one caveat, and slots that spell the same requirement differently -- one
    "gluten free", the next "gluten-free" -- produced two caveats making the
    identical admission about the identical constraint. Found by reading a
    live response in phase 06 with three dietary slots.

    `relax.normalise_terms` is the same function `soften` uses to decide which words
    a dietary requirement protects, and its docstring names this exact pair.
    Reusing it rather than writing a second normaliser is the point: a caveat
    that disagrees with the filter about what "gluten-free" means is how the
    two quietly diverge.
    """
    seen: list[str] = []
    keys: set[frozenset[str]] = set()
    for slot in slots:
        for term in slot.dietary:
            if term.lower() in ENFORCEABLE_DIETARY:
                continue
            key = frozenset(normalise_terms(term))
            if key in keys:
                continue
            keys.add(key)
            # The first spelling wins for display: it is the one the user's own
            # request most likely used.
            seen.append(term)
    return seen


def _base_filters(spec: PlanSpec, slot: SlotSpec, eta: datetime) -> SearchFilters:
    """The constraints that every rung of the ladder shares.

    Everything in here is, by construction, never relaxed: opening hours,
    business status and dietary enforcement have no rung that varies them.
    The ladder only ever rewrites `query_text`, the geographic scope and
    `price_level_max`.

    Opening hours are filtered on unconditionally rather than via
    `constraints.must_be_open`. The plan puts openness in the never-relaxed
    set, and "a closed restaurant is not a weaker match, it is a bad
    recommendation" is not a preference the user should be able to switch off
    by accident. That is also what makes `Candidate.open_at_target` true by
    construction for every candidate we return.
    """
    constraints = spec.constraints
    filters = SearchFilters(
        open_at=eta,
        business_status="OPERATIONAL",
        min_rating=constraints.min_rating,
        price_level_max=slot.price_max,
    )
    if constraints.min_user_rating_count is not None:
        filters = filters.model_copy(
            update={"min_user_rating_count": constraints.min_user_rating_count}
        )
    if any(term.lower() in VEGETARIAN_TERMS for term in slot.dietary):
        filters = filters.model_copy(update={"serves_vegetarian": True})
    # Shared with `validate.category_matches` via `family_for_request`. This
    # used to be a private bare-name lookup here, which meant retrieval and
    # validation disagreed about what a slot categorised "bar" had asked for.
    family = family_for_request(slot.category)
    if family is not None:
        filters = filters.model_copy(update={"primary_type_family": family})
    return filters


def _apply_rung(filters: SearchFilters, rung: Rung) -> SearchFilters:
    """Overlay a rung's relaxations onto the slot's immutable base filters."""
    update: dict[str, object] = {"price_level_max": rung.price_max}
    scope = rung.scope
    update["neighborhood"] = scope.neighborhood
    if scope.center is not None and scope.radius_m is not None:
        update["center_lat"] = scope.center[0]
        update["center_lng"] = scope.center[1]
        update["radius_m"] = scope.radius_m
    else:
        update["center_lat"] = None
        update["center_lng"] = None
        update["radius_m"] = None
    return filters.model_copy(update=update)


def _to_candidate(hit: PlaceHit) -> Candidate:
    return Candidate(
        place_id=hit.place_id,
        name=hit.name,
        primary_type=hit.primary_type,
        types=list(hit.types),
        address=hit.formatted_address,
        rating=hit.rating,
        price_level=price_level_to_rank(hit.price_level),
        lat=hit.latitude,
        lng=hit.longitude,
        source=hit.source,
        # True by construction: `_base_filters` always filters on open_at at
        # this slot's estimated arrival, and no rung relaxes it.
        open_at_target=True,
        summary=hit.snippet,
    )


def estimated_arrivals(spec: PlanSpec) -> list[datetime]:
    """Per-slot arrival estimates, used to filter on opening hours.

    Retrieval runs before anything is chosen, so the real chain of walking
    legs does not exist yet: slot n's arrival depends on which place slot n-1
    ends up being. This estimates it from the planned durations plus an
    even split of the walking budget, which is close enough to pick candidates
    that are open. `retime` replaces these with real Google leg durations once
    the itinerary exists.
    """
    legs = max(len(spec.slots) - 1, 1)
    walk_min = (spec.constraints.walking_budget_m / legs) / WALKING_SPEED_M_PER_MIN
    arrivals = [spec.start_time]
    for slot in spec.slots[:-1]:
        arrivals.append(
            arrivals[-1] + timedelta(minutes=default_duration_for(slot.category) + walk_min)
        )
    return arrivals


def _fill_slot(
    spec: PlanSpec,
    slot: SlotSpec,
    eta: datetime,
    anchor: tuple[float, float] | None,
    vectors: dict[str, list[float]],
    k: int,
    min_candidates: int,
) -> tuple[list[Candidate], list[Relaxation]]:
    """Walk one slot's ladder, stopping at the first rung that clears the bar.

    Returns the candidates and the relaxations the winning rung applied. This
    is the blocking half; the caller runs it off the event loop.
    """
    base = _base_filters(spec, slot, eta)
    rungs = build_rungs(slot, neighborhood=spec.constraints.neighborhood, anchor=anchor)

    best: tuple[list[Candidate], tuple[Relaxation, ...]] = ([], ())
    for rung in rungs:
        hits = semantic_search(
            rung.query_text,
            filters=_apply_rung(base, rung),
            k=k,
            embedding=vectors.get(rung.query_text),
        )
        candidates = [_to_candidate(hit) for hit in hits]
        # Widening is monotonic in principle, but track the best explicitly
        # rather than assume it: a rung that somehow returned fewer must not
        # be able to throw away a better earlier result.
        if len(candidates) > len(best[0]):
            best = (candidates, rung.relaxations)
        if len(candidates) >= min_candidates:
            return candidates, list(rung.relaxations)
    return list(best[0]), list(best[1])


def _pinned_slot(slot: SlotSpec) -> list[Candidate]:
    """A refinement turn's untouched slot: one candidate, the pinned place.

    It still goes through the candidate list rather than straight into the
    itinerary, so `validate`'s hallucination check keeps one rule for every
    stop instead of an exemption the composer could learn to exploit.
    """
    assert slot.keep_place_id is not None
    details = get_details(slot.keep_place_id)
    if details is None:
        return []
    return [_to_candidate(details)]


async def retrieve_candidates(spec: PlanSpec) -> RetrievalResult:
    """Fill every slot with viable candidates. No LLM in the loop.

    One embedding request covers every slot's query text and every softened
    variant the ladder could reach, so walking the ladder never goes back to
    OpenAI. Retrieval itself is two waves: slot 0 first, then slots 1..n
    concurrently, anchored on slot 0's pick so they stay within walking
    distance of it and of each other.
    """
    if not spec.slots:
        return RetrievalResult()

    config = get_model_config().retrieval
    k, min_candidates = config.k, config.min_candidates
    arrivals = estimated_arrivals(spec)

    open_slots = [s for s in spec.slots if s.keep_place_id is None]
    wanted = list(dict.fromkeys(q for slot in open_slots for q in query_variants(slot)))
    settings = get_settings()
    embeddings = await asyncio.to_thread(
        build_embeddings,
        wanted,
        get_model_config().embedding.model,
        settings.openai_api_key,
    )
    vectors = dict(zip(wanted, embeddings, strict=True))

    # An anchor is only ever a place the USER put on the map: the neighborhood
    # they named, or (below) the first stop we picked for them. There is
    # deliberately no fallback centre.
    #
    # There used to be one -- the mean of every place's coordinates -- and it
    # was a silent geographic filter on every request that named no
    # neighborhood. `geo_scopes` starts at the tightest ring, so with no
    # neighborhood the FIRST rung became a 1 km circle around that centroid,
    # which lands in Mission Bay and holds 82 of the corpus's 5,855 places.
    # The rung returned eight of them, cleared `min_candidates`, and the ladder
    # stopped -- so the narrowing was never a relaxation and never earned a
    # caveat. "I want to see an art museum" came back with an American
    # restaurant on Illinois Street, described as having "a nice cultural
    # feel", while 197 museums and galleries sat outside the ring. Found by
    # the phase-05 retrieval evals, and confirmed against the live pipeline.
    #
    # A request that names no neighborhood has not asked for a tight ring, so
    # its first slot searches the city. Compactness is still handled, by the
    # real anchor: slots 1..n hang off slot 0's pick.
    anchor: tuple[float, float] | None = None
    if spec.constraints.neighborhood:
        anchor = await asyncio.to_thread(neighborhood_center, spec.constraints.neighborhood)

    candidates: dict[int, list[Candidate]] = {}
    relaxations: list[Relaxation] = []

    async def resolve(slot: SlotSpec, slot_anchor: tuple[float, float] | None) -> None:
        if slot.keep_place_id is not None:
            candidates[slot.index] = await asyncio.to_thread(_pinned_slot, slot)
            return
        found, applied = await asyncio.to_thread(
            _fill_slot,
            spec,
            slot,
            arrivals[slot.index],
            slot_anchor,
            vectors,
            k,
            min_candidates,
        )
        candidates[slot.index] = found
        relaxations.extend(applied)

    # Wave 1: slot 0 sets the geography for everything after it.
    first, *rest = spec.slots
    await resolve(first, anchor)

    head = candidates.get(first.index) or []
    if head and head[0].lat is not None and head[0].lng is not None:
        anchor = (head[0].lat, head[0].lng)

    # Wave 2: the remaining slots do not depend on each other, only on slot 0.
    if rest:
        await asyncio.gather(*(resolve(slot, anchor) for slot in rest))

    unfilled = [slot.index for slot in spec.slots if not candidates.get(slot.index)]
    for slot in spec.slots:
        if slot.index in unfilled:
            relaxations.append(slot_dropped(slot))

    _annotate_walking_distance(spec, candidates)

    return RetrievalResult(
        candidates={i: c for i, c in candidates.items() if c},
        relaxations=sorted(relaxations, key=lambda r: (r.slot, _STEP_ORDER[r.step])),
        unfilled_slots=unfilled,
    )


_STEP_ORDER: dict[str, int] = {
    "radius": 0,
    "specificity": 1,
    "price": 2,
    "slot_dropped": 3,
}


def _annotate_walking_distance(
    spec: PlanSpec, candidates: dict[int, list[Candidate]]
) -> None:
    """Fill `walk_min_from_prev` from the previous filled slot's top candidate.

    A straight-line estimate, shown to the composer so it can prefer a
    close-by option. `retime` replaces it with real routing after the
    itinerary is chosen.
    """
    previous: Candidate | None = None
    for slot in spec.slots:
        current = candidates.get(slot.index) or []
        if previous is not None and previous.lat is not None and previous.lng is not None:
            for i, candidate in enumerate(current):
                if candidate.lat is None or candidate.lng is None:
                    continue
                minutes = walking_time_min(
                    previous.lat, previous.lng, candidate.lat, candidate.lng
                )
                current[i] = candidate.model_copy(update={"walk_min_from_prev": minutes})
        if current:
            previous = current[0]


# Re-export _VIEW_FOR_TABLE for the test that asserts it covers the allowlist.
__all__ = [
    "ALLOWED_EMBEDDING_TABLES",
    "PlaceDetails",
    "PlaceHit",
    "VEGETARIAN_TERMS",
    "_VIEW_FOR_TABLE",
    "get_details",
    "get_details_many",
    "nearby",
    "neighborhood_center",
    "semantic_search",
]
