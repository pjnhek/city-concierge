"""Query embedding for retrieval.

Ported from v1 `app/retriever.py`, minus the `PgVectorRetriever` class: that
was a framework retriever subclass, and its pgvector similarity query is
superseded by `app/pipeline/retrieve.py`. What is left is the two pure pieces
every retrieval path needs: the pgvector literal format, and a cached
embedding call, rewritten to use the `openai` SDK directly.
"""

from __future__ import annotations

from functools import lru_cache

from openai import OpenAI

from app.config import get_model_config, get_settings


def vector_to_pg(embedding: list[float]) -> str:
    return "[" + ",".join(f"{value:.8f}" for value in embedding) + "]"


@lru_cache(maxsize=4096)
def _embed_cached(query: str, embedding_model: str, api_key: str) -> tuple[float, ...]:
    """Cache OpenAI embeddings keyed on (query, model). The api_key is part of
    the key only for safety; it doesn't affect output for a given (query, model).
    Returns a tuple so the cached value is immutable."""
    client = OpenAI(api_key=api_key)
    response = client.embeddings.create(model=embedding_model, input=query)
    return tuple(response.data[0].embedding)


def build_embedding(
    query: str,
    embedding_model: str | None = None,
    openai_api_key: str | None = None,
) -> list[float]:
    """Generate an OpenAI embedding for a query string.

    Embeddings are deterministic per (query, model), so `_embed_cached` skips
    duplicate round-trips for the life of the process. The cache is
    process-local: a restart pays for the first embedding of each query again.
    """
    settings = get_settings()
    api_key = openai_api_key or settings.openai_api_key
    if not api_key:
        raise RuntimeError("Missing OPENAI_API_KEY for query embedding generation.")
    model = embedding_model or get_model_config().embedding.model
    return list(_embed_cached(query, model, api_key))
