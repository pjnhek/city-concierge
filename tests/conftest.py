"""Shared pytest configuration and fixtures."""

from __future__ import annotations

import pytest

from app.config import get_model_config, get_settings
from app.pipeline.embed import _embed_cached


@pytest.fixture(autouse=True)
def _reset_process_caches():
    """Clear every process-wide lru_cache around each test.

    All three are singletons that outlive a test: `get_settings` and
    `get_model_config` leak env changes forward, and `_embed_cached` leaks a
    fake embedding response into any later test that embeds the same query.
    Clearing them here rather than per-file means a new test file cannot
    reintroduce order-dependent failures by forgetting to.
    """
    caches = (get_settings, get_model_config, _embed_cached)
    for cache in caches:
        cache.cache_clear()
    yield
    for cache in caches:
        cache.cache_clear()
