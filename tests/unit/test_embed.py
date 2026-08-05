"""Query embedding: pgvector literal formatting and the cached OpenAI call.

No network, no database — the OpenAI client is monkeypatched at the
`app.pipeline.embed.OpenAI` binding.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.pipeline import embed


class _FakeEmbeddingsResource:
    def __init__(self, calls: list[dict], vector: list[float]) -> None:
        self._calls = calls
        self.vector = vector

    def create(self, *, model: str, input: str):  # noqa: A002 (matches openai's kwarg name)
        self._calls.append({"model": model, "input": input})
        return SimpleNamespace(data=[SimpleNamespace(embedding=self.vector)])


class _FakeOpenAI:
    """Stand-in for `openai.OpenAI`.

    `build_embedding` constructs a fresh client on every cache miss, so
    request history is tracked on the class (`calls`), not on whichever
    instance happens to be built last.
    """

    calls: list[dict] = []
    last_instance: _FakeOpenAI | None = None

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key
        self.embeddings = _FakeEmbeddingsResource(_FakeOpenAI.calls, [0.1, 0.2, 0.3])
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


class TestBuildEmbedding:
    def setup_method(self):
        # The embedding lru_cache is cleared by the autouse fixture in
        # tests/conftest.py; only the fake's own call log is local to here.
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

        assert result == [0.1, 0.2, 0.3]
        assert _FakeOpenAI.last_instance.api_key == "explicit-key"

    def test_caches_identical_queries(self, monkeypatch):
        monkeypatch.setattr(embed, "OpenAI", _FakeOpenAI)
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key="k"))

        v1 = embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")
        v2 = embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")

        assert v1 == v2 == [0.1, 0.2, 0.3]
        # Only one OpenAI request should have been made across both calls.
        assert len(_FakeOpenAI.calls) == 1

    def test_different_queries_miss_cache(self, monkeypatch):
        monkeypatch.setattr(embed, "OpenAI", _FakeOpenAI)
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key="k"))

        embed.build_embedding("italian", "text-embedding-3-small", openai_api_key="k")
        embed.build_embedding("japanese", "text-embedding-3-small", openai_api_key="k")

        assert len(_FakeOpenAI.calls) == 2

    def test_defaults_embedding_model_from_model_config(self, monkeypatch):
        monkeypatch.setattr(embed, "OpenAI", _FakeOpenAI)
        monkeypatch.setattr(embed, "get_settings", lambda: SimpleNamespace(openai_api_key="k"))
        monkeypatch.setattr(
            embed,
            "get_model_config",
            lambda: SimpleNamespace(embedding=SimpleNamespace(model="text-embedding-3-large")),
        )

        embed.build_embedding("tacos")

        assert _FakeOpenAI.calls[0]["model"] == "text-embedding-3-large"
