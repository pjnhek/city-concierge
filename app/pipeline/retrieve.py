"""Retrieval stage: vector + geo search over place_documents.

Ported from v1 `app/tools/retrieval.py`. In v1 these were LangChain agent
tools an LLM called mid-conversation; v2 has no LLM in the retrieval loop, so
they are called directly as pipeline stage functions (semantic_search and
nearby run per stop, in parallel). Reuses build_embedding() from
app.pipeline.embed so the OpenAI embedding code stays in one place.
"""

from __future__ import annotations

from psycopg2.extras import RealDictCursor
from pydantic import BaseModel

from app.config import get_model_config, get_settings
from app.db import get_conn
from app.pipeline.embed import build_embedding, vector_to_pg
from app.pipeline.filters import SearchFilters, compile_filters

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
    # `nearby()` projects this; semantic_search and get_details do not. Default
    # None keeps both call paths compatible without forcing a separate model.
    dist_m: float | None = None


class PlaceDetails(PlaceHit):
    types: list[str] = []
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


def semantic_search(
    query: str,
    filters: SearchFilters | None = None,
    k: int = 10,
) -> list[PlaceHit]:
    """Vector similarity over place_documents with optional structured filters."""
    model_config = get_model_config()
    settings = get_settings()
    filters = filters or SearchFilters()
    where_fragment, filter_params = compile_filters(filters)
    embedding = build_embedding(
        query,
        embedding_model=model_config.embedding.model,
        openai_api_key=settings.openai_api_key,
    )
    vector_literal = vector_to_pg(embedding)
    view = _view_name()  # validated against ALLOWED_EMBEDDING_TABLES above — safe to f-string

    sql = f"""
        SELECT
            place_id, name, primary_type, formatted_address,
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
    rows = _execute(sql, params)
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
                pd.place_id, pd.name, pd.primary_type, pd.formatted_address,
                pd.latitude, pd.longitude, pd.rating, pd.price_level,
                pd.business_status, pd.source,
                LEFT(pd.embedding_text, 400) AS snippet,
                6371000 * 2 * ASIN(SQRT(
                    POWER(SIN(RADIANS(pd.latitude  - a.latitude)  / 2), 2) +
                    COS(RADIANS(a.latitude)) * COS(RADIANS(pd.latitude)) *
                    POWER(SIN(RADIANS(pd.longitude - a.longitude) / 2), 2)
                )) AS dist_m
            FROM {view} pd, anchor a
            WHERE pd.place_id <> %s
            {where_fragment}
        )
        SELECT
            place_id, name, primary_type, formatted_address,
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


# Re-export _VIEW_FOR_TABLE for the test that asserts it covers the allowlist.
__all__ = [
    "ALLOWED_EMBEDDING_TABLES",
    "PlaceDetails",
    "PlaceHit",
    "_VIEW_FOR_TABLE",
    "get_details",
    "get_details_many",
    "nearby",
    "semantic_search",
]
