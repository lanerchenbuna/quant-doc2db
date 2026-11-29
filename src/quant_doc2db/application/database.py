"""Explicit database connection boundary; public errors never include SQL or DSNs."""

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from quant_doc2db.contracts.errors import ErrorCode, ErrorReport

Connection = psycopg.Connection[dict[str, Any]]

RETRYABLE_PG_ERRORS: tuple[type[psycopg.Error], ...] = (
    psycopg.OperationalError,
    psycopg.errors.SerializationFailure,
    psycopg.errors.DeadlockDetected,
    psycopg.errors.LockNotAvailable,
    psycopg.errors.QueryCanceled,
)


class DatabaseError(Exception):
    def __init__(self, reason: str, *, retryable: bool = False) -> None:
        self.report = ErrorReport(
            error_code=ErrorCode.DB_TRANSIENT if retryable else ErrorCode.STORAGE_FAILED,
            stage="database",
            retryable=retryable,
            reason_code=reason,
        )
        super().__init__(reason)


def connect(dsn: str) -> Connection:
    return psycopg.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=5,
        options=(
            "-c search_path=quant_doc2db,public -c lock_timeout=10000 -c statement_timeout=30000"
        ),
    )


def configured_dsn(env_name: str) -> str:
    value = os.environ.get(env_name)
    if not value:
        raise DatabaseError("DATABASE_DSN_ENV_MISSING")
    return value


@contextmanager
def transaction(
    dsn: str,
    *,
    isolation: str = "READ COMMITTED",
) -> Iterator[Connection]:
    # Every Repository operation owns one short transaction with explicit retry classification.
    if isolation not in {"READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"}:
        raise DatabaseError("INVALID_ISOLATION_LEVEL")
    try:
        with connect(dsn) as conn, conn.transaction():
            conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
            yield conn
    except psycopg.Error as exc:
        retryable = isinstance(exc, RETRYABLE_PG_ERRORS)
        reason = (
            "DATABASE_LOCK_TIMEOUT"
            if isinstance(exc, psycopg.errors.LockNotAvailable)
            else "DATABASE_QUERY_CANCELED"
            if isinstance(exc, psycopg.errors.QueryCanceled)
            else "DATABASE_SERIALIZATION_CONFLICT"
            if isinstance(
                exc, (psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected)
            )
            else "DATABASE_TRANSACTION_FAILED"
        )
        raise DatabaseError(reason, retryable=retryable) from None


def run_with_retry[T](
    operation: Callable[[], T],
    *,
    max_attempts: int = 3,
    backoff_ms: int = 50,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Bounded single-worker retry over whole idempotent transaction units."""
    if max_attempts < 1 or backoff_ms < 0:
        raise ValueError("invalid retry budget")
    attempt = 0
    while True:
        attempt += 1
        try:
            return operation()
        except DatabaseError as exc:
            if not exc.report.retryable or attempt >= max_attempts:
                raise
            if backoff_ms > 0:
                sleep_fn((backoff_ms * attempt) / 1000.0)
