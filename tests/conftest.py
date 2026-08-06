"""Shared pytest configuration and fixtures."""

from __future__ import annotations

import pytest

from app.config import get_model_config, get_settings
from app.pipeline.embed import clear_embedding_cache


@pytest.fixture(autouse=True)
def _reset_process_caches():
    """Clear every process-wide cache around each test.

    All three are singletons that outlive a test: `get_settings` and
    `get_model_config` leak env changes forward, and the embedding cache leaks
    a fake embedding response into any later test that embeds the same query.
    Clearing them here rather than per-file means a new test file cannot
    reintroduce order-dependent failures by forgetting to.

    The embedding cache stopped being an `lru_cache` in phase 04 — batching
    needs to fill individual entries, which `lru_cache` cannot do — so it is
    cleared through its own function rather than `.cache_clear()`.
    """
    def _reset() -> None:
        get_settings.cache_clear()
        get_model_config.cache_clear()
        clear_embedding_cache()

    _reset()
    yield
    _reset()
