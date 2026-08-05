"""Query embedding: pgvector literal formatting and the cached OpenAI call.

No network, no database — the OpenAI client is monkeypatched at the
`app.pipeline.embed.OpenAI` binding.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.pipeline import embed


def _vector_for(query: str) -> list[float]:
    """A distinct, deterministic vector per query.

    Returning the same vector for every input would hide a batch-reassembly
    bug: the whole point of mapping by `data[i].index` is that slot 2 must not
    end up with slot 0's vector.
    """
    seed = float(sum(ord(c) for c in query))
    return [seed, seed + 1.0, seed + 2.0]


class _FakeEmbeddingsResource:
    """Mimics the real API: `input` is a list, and `data` carries `index`.

    Returns `data` in REVERSE order on purpose. The real API documents its
    response as ordered, but the code must key off `index`, and a fake that
    happens to be ordered would never prove that.
    """

    def __init__(self, calls: list[dict]) -> None:
        self._calls = calls

    def create(self, *, model: str, input):  # noqa: A002 (matches openai's kwarg name)
        self._calls.append({"model": model, "input": input})
        items = [
            SimpleNamespace(index=i, embedding=_vector_for(q)) for i, q in enumerate(input)
        ]
        return SimpleNamespace(data=list(reversed(items)))


class _FakeOpenAI:
    """Stand-in for `openai.OpenAI`.

    A fresh client is constructed on every cache miss, so request history is
    tracked on the class (`calls`), not on whichever instance happens to be
    built last.
    """

    calls: list[dict] = []
    last_instance: _FakeOpenAI | None = None

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key
        self.embeddings = _FakeEmbeddingsResource(_FakeOpenAI.calls)
        _FakeOpenAI.last_instance = self


class TestVectorToPg:
    def test_formats_positive_and_negative_values(self):
        assert embed.vector_to_pg([0.125, -0.5, 1.0]) == "[0.12500000,-0.50000000,1.00000000]"

    def test_empty_vector(self):
        assert embed.vector_to_pg([]) == "[]"

    def test_pins_eight_decimal_places(self):
        # pgvector's `::vector` literal parser wants fixed-point decimals, no
        # scientific notation — this is the exact shape it needs, not just
        # "close enough" formatting.
        assert embed.vector_to_pg([1 / 3]) == "[0.33333333]"

    def test_single_value_has_no_trailing_comma(self):
        assert embed.vector_to_pg([0.5]) == "[0.50000000]"


@pytest.fixture
def fake_openai(monkeypatch):
    # The embedding cache is cleared by the autouse fixture in
    # tests/conftest.py; only the fake's own call log is local to here.
    _FakeOpenAI.calls = []
    _FakeOpenAI.last_instance = None
    monkeypatch.setattr(embed, "OpenAI", _FakeOpenAI)
    monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key="k"))
    return _FakeOpenAI


class TestBuildEmbedding:
    def setup_method(self):
        _FakeOpenAI.calls = []
        _FakeOpenAI.last_instance = None

    def test_missing_api_key_raises(self, monkeypatch):
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key=""))
        with pytest.raises(RuntimeError, match="Missing OPENAI_API_KEY"):
            embed.build_embedding("tacos", embedding_model="text-embedding-3-small")

    def test_explicit_api_key_overrides_missing_settings_key(self, monkeypatch):
        # A caller-supplied key should work even if settings has none configured.
        monkeypatch.setattr(embed, "OpenAI", _FakeOpenAI)
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key=""))

        result = embed.build_embedding(
            "tacos", embedding_model="text-embedding-3-small", openai_api_key="explicit-key"
        )

        assert result == _vector_for("tacos")
        assert _FakeOpenAI.last_instance.api_key == "explicit-key"

    def test_caches_identical_queries(self, fake_openai):
        v1 = embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")
        v2 = embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")

        assert v1 == v2 == _vector_for("italian")
        # Only one OpenAI request should have been made across both calls.
        assert len(fake_openai.calls) == 1

    def test_different_queries_miss_cache(self, fake_openai):
        embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")
        embed.build_embedding("japanese", "text-embedding-3-small", openai_api_key="k")

        assert len(fake_openai.calls) == 2

    def test_defaults_embedding_model_from_model_config(self, monkeypatch, fake_openai):
        monkeypatch.setattr(
            embed,
            "get_model_config",
            lambda: SimpleNamespace(embedding=SimpleNamespace(model="text-embedding-3-large")),
        )

        embed.build_embedding("tacos")

        assert fake_openai.calls[0]["model"] == "text-embedding-3-large"


class TestBuildEmbeddings:
    """The batch primitive. This is what keeps a 3-stop request to ONE call."""

    def test_all_queries_in_a_single_request(self, fake_openai):
        queries = ["omakase sushi dinner", "cocktails", "dessert"]

        vectors = embed.build_embeddings(queries, "text-embedding-3-small", openai_api_key="k")

        assert len(fake_openai.calls) == 1
        assert fake_openai.calls[0]["input"] == queries
        assert vectors == [_vector_for(q) for q in queries]

    def test_results_are_matched_by_index_not_by_response_order(self, fake_openai):
        # The fake returns `data` reversed. Pairing by position would hand
        # slot 0 the vector for slot 2.
        queries = ["aaa", "bbb", "ccc"]
        vectors = embed.build_embeddings(queries, "text-embedding-3-small", openai_api_key="k")
        assert vectors == [_vector_for("aaa"), _vector_for("bbb"), _vector_for("ccc")]

    def test_duplicates_are_collapsed_but_still_returned_per_position(self, fake_openai):
        vectors = embed.build_embeddings(
            ["dinner", "drinks", "dinner"], "text-embedding-3-small", openai_api_key="k"
        )
        assert fake_openai.calls[0]["input"] == ["dinner", "drinks"]
        assert vectors[0] == vectors[2] == _vector_for("dinner")
        assert len(vectors) == 3

    def test_only_uncached_queries_are_sent(self, fake_openai):
        embed.build_embeddings(["dinner"], "text-embedding-3-small", openai_api_key="k")
        embed.build_embeddings(
            ["dinner", "drinks"], "text-embedding-3-small", openai_api_key="k"
        )

        assert len(fake_openai.calls) == 2
        assert fake_openai.calls[1]["input"] == ["drinks"]

    def test_a_fully_cached_batch_makes_no_request(self, fake_openai):
        embed.build_embeddings(["a", "b"], "text-embedding-3-small", openai_api_key="k")
        embed.build_embeddings(["b", "a"], "text-embedding-3-small", openai_api_key="k")
        assert len(fake_openai.calls) == 1

    def test_empty_list_makes_no_request(self, fake_openai):
        assert embed.build_embeddings([], "text-embedding-3-small", openai_api_key="k") == []
        assert fake_openai.calls == []

    def test_the_same_query_under_two_models_is_cached_separately(self, fake_openai):
        embed.build_embeddings(["dinner"], "text-embedding-3-small", openai_api_key="k")
        embed.build_embeddings(["dinner"], "text-embedding-3-large", openai_api_key="k")
        assert len(fake_openai.calls) == 2

    def test_build_embedding_shares_the_batch_cache(self, fake_openai):
        # One cache, not two. If these diverged, the ladder's re-embed would
        # silently re-pay for a vector the initial batch already fetched.
        embed.build_embeddings(["dinner"], "text-embedding-3-small", openai_api_key="k")
        embed.build_embedding("dinner", "text-embedding-3-small", openai_api_key="k")
        assert len(fake_openai.calls) == 1

    def test_missing_api_key_raises_before_any_request(self, monkeypatch):
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key=""))
        with pytest.raises(RuntimeError, match="Missing OPENAI_API_KEY"):
            embed.build_embeddings(["tacos"], embedding_model="text-embedding-3-small")


class TestEmbeddingCacheBound:
    def test_cache_evicts_oldest_beyond_the_bound(self, fake_openai, monkeypatch):
        # The API process is long-lived and shares 12 GB with Postgres; an
        # unbounded dict of 1536-float vectors is a slow leak.
        monkeypatch.setattr(embed, "EMBEDDING_CACHE_MAXSIZE", 3)
        for i in range(5):
            embed.build_embedding(f"q{i}", "text-embedding-3-small", openai_api_key="k")
        assert embed.embedding_cache_size() == 3

    def test_clear_empties_it(self, fake_openai):
        embed.build_embedding("dinner", "text-embedding-3-small", openai_api_key="k")
        assert embed.embedding_cache_size() == 1
        embed.clear_embedding_cache()
        assert embed.embedding_cache_size() == 0
