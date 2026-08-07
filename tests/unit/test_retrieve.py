"""Retrieval stage tests.

Ported from v1 `tests/unit/test_tools_retrieval.py`, dropped down to
`monkeypatch` (this repo has no pytest-mock dependency) and pointed at the
renamed schema: v1's place_embeddings_v2/place_documents_v2 became v2's
place_embeddings/place_documents (see app/pipeline/retrieve.py's
ALLOWED_EMBEDDING_TABLES). Every test here runs with no network and no
database: get_conn and build_embedding are monkeypatched.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from app.pipeline import retrieve
from app.pipeline.filters import SearchFilters
from app.pipeline.models import SlotSpec
from app.pipeline.relax import normalise_terms
from app.pipeline.retrieve import (
    _VIEW_FOR_TABLE,
    ALLOWED_EMBEDDING_TABLES,
    PlaceDetails,
    PlaceHit,
    _view_name,
    get_details,
    get_details_many,
    nearby,
    semantic_search,
    unenforceable_dietary,
)

# --- contract test for the view mapping ------------------------------------


def test_view_for_table_covers_allowlist() -> None:
    """Every entry in ALLOWED_EMBEDDING_TABLES must have a view in the map."""
    assert set(_VIEW_FOR_TABLE.keys()) == set(ALLOWED_EMBEDDING_TABLES)


class TestViewName:
    def test_resolves_configured_table_to_its_view(self, monkeypatch) -> None:
        class FakeRetrieval:
            embedding_table = "place_embeddings"

        class FakeModelConfig:
            retrieval = FakeRetrieval()

        monkeypatch.setattr(retrieve, "get_model_config", lambda: FakeModelConfig())
        assert _view_name() == "place_documents"

    def test_rejects_table_outside_allowlist(self, monkeypatch) -> None:
        # A stale/misconfigured EMBEDDING_TABLE (e.g. a dropped v1 table name)
        # must fail closed here, since this is what stands between config and
        # an f-string interpolated straight into SQL.
        class FakeRetrieval:
            embedding_table = "place_embeddings_v2"

        class FakeModelConfig:
            retrieval = FakeRetrieval()

        monkeypatch.setattr(retrieve, "get_model_config", lambda: FakeModelConfig())
        with pytest.raises(ValueError, match="must be one of"):
            _view_name()


# --- smoke tests -----------------------------------------------------------


def test_pydantic_models_construct() -> None:
    hit = PlaceHit(place_id="abc", name="X", source="google_places", similarity=0.5)
    assert hit.place_id == "abc"
    details = PlaceDetails(
        place_id="abc",
        name="X",
        source="google_places",
        similarity=0.0,
        types=["bar"],
    )
    assert details.types == ["bar"]


# --- fake cursor / connection plumbing -------------------------------------


class FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.executed_sql: str = ""
        self.executed_params: list = []
        # Vector queries issue `SET LOCAL` statements before the query itself,
        # so the full sequence is kept for tests that care about them while
        # `executed_sql` stays the last real statement for everyone else.
        self.statements: list[tuple[str, list]] = []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: list | None = None) -> None:
        self.statements.append((sql, list(params or [])))
        self.executed_sql = sql
        self.executed_params = list(params or [])

    def fetchall(self) -> list[dict]:
        return self.rows


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor

    def cursor(self, **_kwargs: Any) -> FakeCursor:  # ignore cursor_factory
        return self._cursor


@pytest.fixture
def patch_get_conn(monkeypatch):
    """Returns a helper that patches get_conn() to yield a FakeConnection
    over the given rows, and exposes the FakeCursor for assertions."""

    def _patch(rows: list[dict]) -> FakeCursor:
        cursor = FakeCursor(rows)
        connection = FakeConnection(cursor)

        @contextmanager
        def fake_get_conn():
            yield connection

        monkeypatch.setattr(retrieve, "get_conn", fake_get_conn)
        return cursor

    return _patch


# --- semantic_search -------------------------------------------------------


def test_semantic_search_builds_expected_sql_with_no_filters(patch_get_conn, monkeypatch) -> None:
    cursor = patch_get_conn(
        [
            {
                "place_id": "abc",
                "name": "Tartine",
                "primary_type": "bakery",
                "formatted_address": "600 Guerrero St",
                "latitude": 37.76,
                "longitude": -122.42,
                "rating": 4.6,
                "price_level": "PRICE_LEVEL_MODERATE",
                "business_status": "OPERATIONAL",
                "source": "google_places",
                "similarity": 0.95,
                "snippet": "Name: Tartine\n...",
            }
        ]
    )
    monkeypatch.setattr(retrieve, "build_embedding", lambda *a, **kw: [0.1, 0.2, 0.3])

    hits = semantic_search("croissants", k=5)

    # business_status default OPERATIONAL + min_user_rating_count default 50
    # are both present unless explicitly disabled.
    assert f"FROM {_view_name()}" in cursor.executed_sql
    assert "ORDER BY embedding <=> %s::vector" in cursor.executed_sql
    assert "embedding_model = %s" in cursor.executed_sql
    assert "business_status = %s" in cursor.executed_sql
    assert "user_rating_count >= %s" in cursor.executed_sql

    # Last two params should be the vector literal and the LIMIT.
    assert cursor.executed_params[-1] == 5  # k * _OVERFETCH_FACTOR == 5*1
    assert cursor.executed_params[-2].startswith("[")  # vector literal

    assert len(hits) == 1
    assert hits[0].name == "Tartine"
    assert hits[0].similarity == 0.95


def test_semantic_search_injects_filter_fragments(patch_get_conn, monkeypatch) -> None:
    cursor = patch_get_conn([])
    monkeypatch.setattr(retrieve, "build_embedding", lambda *a, **kw: [0.1])

    semantic_search(
        "wine bar",
        SearchFilters(
            min_rating=4.5,
            outdoor_seating=True,
            min_user_rating_count=100,
        ),
        k=3,
    )

    sql = cursor.executed_sql
    assert "rating >= %s" in sql
    assert "outdoor_seating = %s" in sql
    assert "user_rating_count >= %s" in sql
    # 4.5, 100, True should all be in params.
    assert 4.5 in cursor.executed_params
    assert 100 in cursor.executed_params
    assert True in cursor.executed_params


def test_semantic_search_passes_configured_embedding_model_to_build_embedding(
    patch_get_conn, monkeypatch
) -> None:
    """The model used to embed the query and the model filtered on in SQL
    must be the same one — otherwise the WHERE clause silently drops every
    row from the current embedding generation."""
    patch_get_conn([])
    captured: dict[str, Any] = {}

    def fake_build_embedding(query, embedding_model=None, openai_api_key=None):
        captured["embedding_model"] = embedding_model
        return [0.1]

    monkeypatch.setattr(retrieve, "build_embedding", fake_build_embedding)

    semantic_search("dumplings")

    model_config = retrieve.get_model_config()
    assert captured["embedding_model"] == model_config.embedding.model


# --- nearby ----------------------------------------------------------------


def test_nearby_excludes_anchor_and_filters_distance(patch_get_conn) -> None:
    cursor = patch_get_conn(
        [
            {
                "place_id": "ChIJtest_neighbor1_a",
                "name": "Bar Next Door",
                "primary_type": "bar",
                "formatted_address": "601 Guerrero St",
                "latitude": 37.76,
                "longitude": -122.42,
                "rating": 4.4,
                "price_level": "PRICE_LEVEL_MODERATE",
                "business_status": "OPERATIONAL",
                "source": "google_places",
                "similarity": 0.0,
                "snippet": "...",
            }
        ]
    )

    hits = nearby("anchor_id", radius_m=500, k=10)

    sql = cursor.executed_sql
    assert "FROM places_raw" in sql
    assert f"FROM {_view_name()} pd" in sql
    assert "WHERE dist_m <= %s" in sql
    assert "ORDER BY dist_m ASC" in sql
    # Anchor self-exclusion: anchor place_id passed twice (anchor lookup + neighbor exclusion).
    assert cursor.executed_params[0] == "anchor_id"
    assert cursor.executed_params[1] == "anchor_id"
    # radius_m and k are the last two params.
    assert cursor.executed_params[-2] == 500
    assert cursor.executed_params[-1] == 10
    assert len(hits) == 1


def test_nearby_projects_dist_m_in_select_and_returns_it(patch_get_conn) -> None:
    """nearby() must SELECT dist_m alongside existing fields so downstream
    stages can score candidates by route impact."""
    cursor = patch_get_conn(
        [
            {
                "place_id": "ChIJtest_p2_aaaaaaaa",
                "name": "near",
                "primary_type": "Bar",
                "formatted_address": "...",
                "latitude": 37.78,
                "longitude": -122.41,
                "rating": 4.5,
                "price_level": None,
                "business_status": "OPERATIONAL",
                "source": "google_places",
                "similarity": 0.0,
                "snippet": "snippet",
                "dist_m": 250.0,
            }
        ]
    )
    hits = nearby(place_id="ChIJtest_anchor_aaaa", radius_m=800)
    assert "dist_m" in cursor.executed_sql
    assert hits[0].dist_m == 250.0


def test_place_hit_dist_m_defaults_to_none() -> None:
    """Backward compatibility: semantic_search rows have no dist_m column,
    so PlaceHit must accept missing dist_m and default to None."""
    hit = PlaceHit(
        place_id="ChIJtest_p1_aaaaaaaa",
        name="x",
        source="google_places",
        similarity=0.7,
    )
    assert hit.dist_m is None


# --- get_details -----------------------------------------------------------


def test_get_details_returns_none_when_missing(patch_get_conn) -> None:
    patch_get_conn([])
    assert get_details("nonexistent_id") is None


def test_get_details_returns_place_details_when_found(patch_get_conn) -> None:
    patch_get_conn(
        [
            {
                "place_id": "abc",
                "name": "Tartine",
                "primary_type": "bakery",
                "types": ["bakery", "cafe"],
                "formatted_address": "600 Guerrero St",
                "latitude": 37.76,
                "longitude": -122.42,
                "rating": 4.6,
                "user_rating_count": 1234,
                "price_level": "PRICE_LEVEL_MODERATE",
                "business_status": "OPERATIONAL",
                "website_uri": "https://tartinebakery.com",
                "maps_uri": "https://maps.google.com/?cid=...",
                "editorial_summary": "Iconic SF bakery.",
                "regular_opening_hours": {"periods": []},
                "source": "google_places",
                "snippet": "Name: Tartine\n...",
                "similarity": 0.0,
            }
        ]
    )
    details = get_details("abc")
    assert details is not None
    assert details.types == ["bakery", "cafe"]
    assert details.user_rating_count == 1234


# --- get_details_many ------------------------------------------------------


def _details_row(place_id: str) -> dict:
    return {
        "place_id": place_id,
        "name": f"Place {place_id}",
        "primary_type": "restaurant",
        "types": ["restaurant"],
        "formatted_address": "1 Main",
        "latitude": 37.7,
        "longitude": -122.4,
        "rating": 4.5,
        "user_rating_count": 100,
        "price_level": "PRICE_LEVEL_MODERATE",
        "business_status": "OPERATIONAL",
        "website_uri": f"https://{place_id}.example",
        "maps_uri": "https://maps.google.com/?cid=1",
        "editorial_summary": None,
        "regular_opening_hours": {},
        "source": "google_places",
        "snippet": "x",
        "similarity": 0.0,
    }


def test_get_details_many_empty_input_skips_db_call() -> None:
    """Empty list short-circuits: no SQL, no round-trip. Important when an
    early-stage plan has zero stops; we don't want to query for ANY([])."""
    # No patch fixture used: if it tried to hit the DB the test would fail
    # because there's no connection mocked.
    assert get_details_many([]) == {}


def test_get_details_many_returns_keyed_dict(patch_get_conn) -> None:
    """The contract: input list of N place_ids -> output dict of up-to-N rows
    keyed by place_id. Order doesn't matter; presence does."""
    cursor = patch_get_conn(
        [_details_row("ChIJtest_p1_aaaaaaaa"), _details_row("ChIJtest_p2_aaaaaaaa")]
    )
    out = get_details_many(["ChIJtest_p1_aaaaaaaa", "ChIJtest_p2_aaaaaaaa"])

    assert set(out.keys()) == {"ChIJtest_p1_aaaaaaaa", "ChIJtest_p2_aaaaaaaa"}
    assert out["ChIJtest_p1_aaaaaaaa"].place_id == "ChIJtest_p1_aaaaaaaa"
    assert out["ChIJtest_p2_aaaaaaaa"].place_id == "ChIJtest_p2_aaaaaaaa"
    assert out["ChIJtest_p1_aaaaaaaa"].website_uri == "https://ChIJtest_p1_aaaaaaaa.example"
    # Single SQL execute — this is the whole point of batching vs N round-trips.
    assert cursor.executed_sql.count("ANY") == 1
    # Params: a single list of place_ids passed as the ANY operand.
    assert cursor.executed_params == [["ChIJtest_p1_aaaaaaaa", "ChIJtest_p2_aaaaaaaa"]]


def test_get_details_many_omits_missing_ids_silently(patch_get_conn) -> None:
    """If a requested place_id isn't in the DB, it's simply absent from the
    result dict: no error, no None placeholder."""
    patch_get_conn([_details_row("ChIJtest_p1_aaaaaaaa")])  # p2 not in DB
    out = get_details_many(["ChIJtest_p1_aaaaaaaa", "ChIJtest_p2_aaaaaaaa"])
    assert "ChIJtest_p1_aaaaaaaa" in out
    assert "ChIJtest_p2_aaaaaaaa" not in out


# --- filtered-vector recall settings ---------------------------------------


def test_semantic_search_enables_iterative_index_scan(patch_get_conn, monkeypatch) -> None:
    """A vector query must configure HNSW to keep scanning past the filter.

    Without this an HNSW scan finds the ef_search nearest vectors first and
    applies the WHERE clause afterwards, so a selective filter returns zero
    rows while matching rows exist. It is a SILENT failure -- the caller sees
    a legitimate-looking empty result -- and it lands hardest on the
    relaxation ladder, whose entire job is tightly-filtered slots.

    tests/e2e/test_retrieval_corpus.py proves the recall against real data;
    this pins the setting so the fix cannot be dropped without a red test on
    a machine with no database.
    """
    cursor = patch_get_conn([])
    monkeypatch.setattr(retrieve, "build_embedding", lambda *a, **kw: [0.1, 0.2, 0.3])

    semantic_search("tacos", filters=SearchFilters(), k=5)

    settings = [sql for sql, _ in cursor.statements if sql.startswith("SET LOCAL")]
    assert any("hnsw.iterative_scan" in s for s in settings)
    assert any("hnsw.max_scan_tuples" in s for s in settings)
    # SET LOCAL is transaction-scoped, so it cannot leak to the next borrower
    # of the same pooled connection.
    assert all(s.startswith("SET LOCAL") for s in settings)


def test_non_vector_queries_do_not_pay_for_scan_settings(patch_get_conn) -> None:
    # get_details is a primary-key lookup; there is no index to tune and no
    # reason to spend two extra round-trips on it.
    cursor = patch_get_conn([])
    get_details("ChIJIQBpAG2ahYAR_6128GcTUEo")
    assert not [sql for sql, _ in cursor.statements if sql.startswith("SET LOCAL")]


class TestUnenforceableDietary:
    """The caveat side of the dietary story.

    Nothing covered this function before phase 06, which is how the duplicate
    below reached a live response: three slots, and two of them spelled the
    same requirement differently.
    """

    @staticmethod
    def _slot(index: int, dietary: list[str]) -> SlotSpec:
        return SlotSpec(index=index, category="restaurant", query_text="dinner", dietary=dietary)

    def test_vegetarian_is_enforceable_and_earns_no_caveat(self) -> None:
        # It is the one term `serves_vegetarian` actually means.
        assert unenforceable_dietary([self._slot(0, ["vegetarian"])]) == []

    def test_vegan_earns_a_caveat_even_though_it_binds_the_filter(self) -> None:
        # A vegetarian bakery uses butter and eggs. The filter narrows; the
        # data cannot promise.
        assert unenforceable_dietary([self._slot(0, ["vegan"])]) == ["vegan"]

    def test_one_requirement_spelled_two_ways_is_one_caveat(self) -> None:
        # The defect. Each of these becomes a caveat sentence, so two
        # spellings produced two sentences making the identical admission
        # about the identical constraint.
        slots = [self._slot(0, ["gluten free"]), self._slot(1, ["gluten-free"])]
        assert unenforceable_dietary(slots) == ["gluten free"]

    def test_the_first_spelling_is_the_one_shown(self) -> None:
        slots = [self._slot(0, ["Gluten-Free"]), self._slot(1, ["gluten free"])]
        assert unenforceable_dietary(slots) == ["Gluten-Free"]

    def test_genuinely_different_requirements_each_get_a_caveat(self) -> None:
        slots = [self._slot(0, ["halal"]), self._slot(1, ["kosher"]), self._slot(2, ["halal"])]
        assert unenforceable_dietary(slots) == ["halal", "kosher"]

    def test_it_agrees_with_the_normaliser_soften_protects_words_with(self) -> None:
        # If these two ever disagree about what "gluten-free" is, a caveat
        # will claim something the filter did not do.
        assert normalise_terms("gluten-free") == normalise_terms("gluten free")
