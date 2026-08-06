"""Query embedding for retrieval.

Ported from v1 `app/retriever.py`, minus the `PgVectorRetriever` class: that
was a framework retriever subclass, and its pgvector similarity query is
superseded by `app/pipeline/retrieve.py`. What is left is the two pure pieces
every retrieval path needs: the pgvector literal format, and a cached
embedding call, rewritten to use the `openai` SDK directly.

Phase 04 made the batch call the primitive. `retrieve_candidates` embeds every
slot's query text — and every softened variant the relaxation ladder might
need — in ONE request, so a 3-stop itinerary costs one embedding round-trip
rather than three or nine. `build_embedding` is now the single-item case of
`build_embeddings`.

That is also why the cache is an explicit bounded dict rather than an
`lru_cache`: a batch call needs to look up and *fill* individual entries, and
`lru_cache` on a one-query function can do neither.
"""

from __future__ import annotations

from collections import OrderedDict

from openai import OpenAI

from app.config import get_model_config, get_settings

# Roughly a day of demo traffic at 1536 floats each (~12 KB per entry, so
# ~50 MB full). Bounded because the API process is long-lived and shares
# 12 GB with Postgres.
EMBEDDING_CACHE_MAXSIZE = 4096

# Keyed on (query, model). The API key is deliberately NOT part of the key:
# embeddings are a pure function of query and model, so two keys for the same
# OpenAI account would only halve the hit rate.
_cache: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()


def clear_embedding_cache() -> None:
    """Drop every cached embedding. Called between tests by the autouse fixture."""
    _cache.clear()


def embedding_cache_size() -> int:
    return len(_cache)


def _cache_get(query: str, model: str) -> tuple[float, ...] | None:
    key = (query, model)
    value = _cache.get(key)
    if value is not None:
        _cache.move_to_end(key)
    return value


def _cache_put(query: str, model: str, value: tuple[float, ...]) -> None:
    _cache[(query, model)] = value
    _cache.move_to_end((query, model))
    while len(_cache) > EMBEDDING_CACHE_MAXSIZE:
        _cache.popitem(last=False)


def vector_to_pg(embedding: list[float]) -> str:
    return "[" + ",".join(f"{value:.8f}" for value in embedding) + "]"


def _resolve(embedding_model: str | None, openai_api_key: str | None) -> tuple[str, str]:
    api_key = openai_api_key or get_settings().openai_api_key
    if not api_key:
        raise RuntimeError("Missing OPENAI_API_KEY for query embedding generation.")
    model = embedding_model or get_model_config().embedding.model
    return model, api_key


def build_embeddings(
    queries: list[str],
    embedding_model: str | None = None,
    openai_api_key: str | None = None,
) -> list[list[float]]:
    """Embed many queries in a single OpenAI request.

    Only the queries not already cached are sent, and duplicates within the
    batch are collapsed, so embedding ["dinner", "dinner", "drinks"] costs one
    request with two inputs. Results come back in the order `queries` were
    given, duplicates included.

    The response is reassembled by `data[i].index` rather than by position:
    the API documents them as ordered, but the index is the authoritative
    mapping and relying on order would silently pair the wrong vector with the
    wrong slot if that ever changed.
    """
    if not queries:
        return []

    model, api_key = _resolve(embedding_model, openai_api_key)

    # dict, not set: preserves first-seen order so the request is deterministic,
    # which keeps recorded-fixture tests stable.
    misses = list(dict.fromkeys(q for q in queries if _cache_get(q, model) is None))

    if misses:
        client = OpenAI(api_key=api_key)
        response = client.embeddings.create(model=model, input=misses)
        for item in response.data:
            _cache_put(misses[item.index], model, tuple(item.embedding))

    out: list[list[float]] = []
    for query in queries:
        cached = _cache_get(query, model)
        if cached is None:  # pragma: no cover - only if the API omits an input
            raise RuntimeError(f"embedding provider returned no vector for {query!r}")
        out.append(list(cached))
    return out


def build_embedding(
    query: str,
    embedding_model: str | None = None,
    openai_api_key: str | None = None,
) -> list[float]:
    """Generate an OpenAI embedding for a single query string.

    Embeddings are deterministic per (query, model), so the cache skips
    duplicate round-trips for the life of the process. The cache is
    process-local: a restart pays for the first embedding of each query again.
    """
    return build_embeddings([query], embedding_model, openai_api_key)[0]
