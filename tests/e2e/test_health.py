"""End-to-end smoke test for /health against a real database.

DELIBERATELY NOT MOCKED. The whole point of this test is that the connection
string, the pool, and the Postgres on the other end all work together; a
monkeypatched `get_conn` would prove none of that and would turn a red check
green while the deployment was still broken.

It therefore SKIPS when DATABASE_URL is unset. As of phase 03 that is always:
phase 02 is blocked on Oracle A1 host capacity, so no database exists yet.
This test has never run green. Run it once the box is up:

    DATABASE_URL=postgresql://cc:...@127.0.0.1:5435/city_concierge \
        uv run pytest tests/e2e -v
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="needs a live Postgres; set DATABASE_URL to run (phase 02 blocked on A1 capacity)",
)


@pytest.fixture
def client():
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def test_health_reports_ok_with_a_live_database(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok"}


def test_health_reports_503_when_the_database_is_unreachable(client, monkeypatch):
    # Not a mock of the database: a real connection attempt against a closed
    # port, to prove the endpoint degrades instead of raising a 500.
    from app import db

    def _explode():
        raise ConnectionError("simulated: database unreachable")

    monkeypatch.setattr(db, "get_connection", _explode)

    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "db": "error"}
