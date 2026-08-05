"""Pool lifecycle guards.

These run without a live Postgres: every assertion here is about validation
that happens *before* psycopg2 opens a socket, or about pool bookkeeping.
"""

from __future__ import annotations

import pytest
from psycopg2.pool import PoolError

from app import db


@pytest.fixture(autouse=True)
def _reset_pool():
    db.close_db_pool()
    yield
    db.close_db_pool()


class TestInitDbPoolValidation:
    @pytest.mark.parametrize(
        ("min_conn", "max_conn", "message"),
        [
            (-1, 10, "greater than or equal to 0"),
            (0, 0, "greater than or equal to 1"),
            (5, 2, "cannot exceed"),
        ],
    )
    def test_rejects_impossible_sizes(self, min_conn, max_conn, message):
        with pytest.raises(ValueError, match=message):
            db.init_db_pool("postgresql://cc:pw@127.0.0.1:1/db", min_conn, max_conn)

    def test_validation_runs_before_any_connection_attempt(self):
        # The DSN below points at a closed port. If validation were ordered
        # after pool construction this would hang or raise OperationalError
        # instead of ValueError.
        with pytest.raises(ValueError):
            db.init_db_pool("postgresql://cc:pw@127.0.0.1:1/db", 5, 2)


class TestReturnConnection:
    def test_closes_connection_when_pool_is_gone(self):
        # Lifespan shutdown can run while a request still holds a connection.
        class FakeConn:
            def __init__(self):
                self.closed_count = 0

            def close(self):
                self.closed_count += 1

        conn = FakeConn()
        db.return_connection(conn)  # type: ignore[arg-type]
        assert conn.closed_count == 1

    def test_swallows_close_failure_when_pool_is_gone(self):
        class ExplodingConn:
            def close(self):
                raise RuntimeError("socket already disposed")

        db.return_connection(ExplodingConn())  # type: ignore[arg-type]

    def test_discards_connection_when_pool_closes_mid_return(self, monkeypatch):
        # Shutdown can run between reading `_pool` and calling putconn. The
        # pool has already closed every socket, but psycopg2 raises PoolError
        # on the late return -- and this runs inside a `finally`, so letting it
        # propagate would replace whatever exception the request was raising.
        class ClosedPool:
            def putconn(self, conn, close=False):
                raise PoolError("connection pool is closed")

        class FakeConn:
            def __init__(self):
                self.closed_count = 0

            def close(self):
                self.closed_count += 1

        monkeypatch.setattr(db, "_pool", ClosedPool())
        conn = FakeConn()
        db.return_connection(conn)  # type: ignore[arg-type]

        assert conn.closed_count == 1

    def test_does_not_swallow_unrelated_pool_errors(self, monkeypatch):
        # Only the closed-pool race is recoverable. A genuine bug (e.g.
        # returning a connection this pool never issued) must still surface.
        class AngryPool:
            def putconn(self, conn, close=False):
                raise ValueError("returning a connection from the wrong pool")

        monkeypatch.setattr(db, "_pool", AngryPool())
        with pytest.raises(ValueError, match="wrong pool"):
            db.return_connection(object())  # type: ignore[arg-type]


class TestReturnConnectionSafely:
    def test_rolls_back_before_returning_to_pool(self, monkeypatch):
        # A connection handed back mid-transaction poisons the next borrower.
        returned: list[tuple[object, bool]] = []

        class FakeConn:
            closed = 0

            def __init__(self):
                self.rolled_back = False

            def rollback(self):
                self.rolled_back = True

        monkeypatch.setattr(
            db, "return_connection", lambda c, *, close=False: returned.append((c, close))
        )
        conn = FakeConn()
        db._return_connection_safely(conn)  # type: ignore[arg-type]

        assert conn.rolled_back is True
        assert returned == [(conn, False)]

    def test_discards_connection_whose_rollback_fails(self, monkeypatch):
        returned: list[tuple[object, bool]] = []

        class BrokenConn:
            closed = 0

            def rollback(self):
                raise RuntimeError("connection reset by peer")

        monkeypatch.setattr(
            db, "return_connection", lambda c, *, close=False: returned.append((c, close))
        )
        conn = BrokenConn()
        db._return_connection_safely(conn)  # type: ignore[arg-type]

        assert returned == [(conn, True)]

    def test_discards_already_closed_connection(self, monkeypatch):
        returned: list[tuple[object, bool]] = []

        class ClosedConn:
            closed = 1

        monkeypatch.setattr(
            db, "return_connection", lambda c, *, close=False: returned.append((c, close))
        )
        conn = ClosedConn()
        db._return_connection_safely(conn)  # type: ignore[arg-type]

        assert returned == [(conn, True)]
