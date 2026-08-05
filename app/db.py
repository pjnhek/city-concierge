"""Process-local psycopg2 connection pool.

Ported from v1's `app/db_pool.py` + `app/db.py`, merged into one module: the
split existed so `db.py` could hold FastAPI-specific dependency wiring, and
v2 has one dependency function. The lifecycle guarantees are unchanged.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from threading import Lock

from psycopg2.extensions import connection
from psycopg2.pool import PoolError, ThreadedConnectionPool

from .config import get_settings

logger = logging.getLogger(__name__)

_pool: ThreadedConnectionPool | None = None
_pool_config: tuple[str, int, int] | None = None
_pool_lock = Lock()


def init_db_pool(
    database_url: str,
    min_connections: int,
    max_connections: int,
) -> ThreadedConnectionPool:
    """Create the process-local DB pool if it does not already exist.

    Raises if called a second time with different parameters — silently
    keeping the original pool would mean later callers think they are talking
    to one database while actually borrowing from another.
    """
    if min_connections < 0:
        raise ValueError("db_pool_min_connections must be greater than or equal to 0.")
    if max_connections < 1:
        raise ValueError("db_pool_max_connections must be greater than or equal to 1.")
    if min_connections > max_connections:
        raise ValueError("db_pool_min_connections cannot exceed db_pool_max_connections.")

    global _pool, _pool_config
    with _pool_lock:
        requested = (database_url, min_connections, max_connections)
        if _pool is not None:
            if _pool_config != requested:
                raise RuntimeError(
                    "init_db_pool was called with different parameters than the "
                    "existing pool. Call close_db_pool() before re-initialising."
                )
            return _pool
        _pool = ThreadedConnectionPool(min_connections, max_connections, dsn=database_url)
        _pool_config = requested
        return _pool


def close_db_pool() -> None:
    """Close every connection owned by the process-local pool."""
    global _pool, _pool_config
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None
            _pool_config = None


def _ensure_db_pool() -> ThreadedConnectionPool:
    pool = _pool
    if pool is not None:
        return pool

    settings = get_settings()
    return init_db_pool(
        settings.require_database_url(),
        settings.db_pool_min_connections,
        settings.db_pool_max_connections,
    )


def get_connection() -> connection:
    """Borrow a connection from the shared pool, creating the pool lazily."""
    return _ensure_db_pool().getconn()


def _close_quietly(conn: connection) -> None:
    """Close a connection the pool can no longer take back.

    The close can itself raise if psycopg2 already disposed of the socket. The
    connection is dead either way, and this runs from `finally` blocks during
    shutdown, where a traceback would mask whatever the request was actually
    doing.
    """
    try:
        conn.close()
    except Exception:
        logger.debug("conn.close() raised while discarding a connection; ignoring.", exc_info=True)


def return_connection(conn: connection, *, close: bool = False) -> None:
    """Return a borrowed connection to the shared pool.

    Two ways the pool can be gone by the time a request finishes, because
    lifespan shutdown can run while a request is still in flight:

      * `_pool` is already None, or
      * `_pool` was read before `close_db_pool()` ran and `putconn` now hits a
        closed pool. `closeall()` has already closed every socket, so the
        connection needs no further cleanup, but psycopg2 raises `PoolError`
        rather than ignoring the late return, and this is called from a
        `finally` block where that would replace the request's own exception.

    Both degrade to closing the connection directly instead of propagating.
    """
    pool = _pool
    if pool is None:
        _close_quietly(conn)
        return

    try:
        pool.putconn(conn, close=close)
    except PoolError:
        logger.debug(
            "return_connection: pool closed between lookup and putconn; discarding connection.",
            exc_info=True,
        )
        _close_quietly(conn)


def _return_connection_safely(conn: connection) -> None:
    """Roll back and hand the connection back, or discard it if it is unusable.

    A connection returned mid-transaction poisons the next borrower, so the
    rollback is not optional; if even that fails the connection is closed
    rather than pooled.
    """
    close_connection = False
    try:
        if conn.closed:
            close_connection = True
        else:
            conn.rollback()
    except Exception:
        logger.warning(
            "Failed to reset DB connection before returning it to the pool.",
            exc_info=True,
        )
        close_connection = True
    return_connection(conn, close=close_connection)


def get_db() -> Generator[connection, None, None]:
    """FastAPI dependency yielding a pooled connection."""
    conn = get_connection()
    try:
        yield conn
    finally:
        _return_connection_safely(conn)


@contextmanager
def get_conn() -> Generator[connection, None, None]:
    """Context-manager connection for pipeline stages and scripts."""
    conn = get_connection()
    try:
        yield conn
    finally:
        _return_connection_safely(conn)
