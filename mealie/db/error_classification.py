"""Stable classification of database failures for the operational surface.

Kept in its own module so both the engine/session setup (``db_setup``) and the HTTP exception
layer (``db.exceptions``) can import it without a circular dependency.
"""

from __future__ import annotations

from typing import Literal

from sqlalchemy.exc import (
    DBAPIError,
    OperationalError,
    SQLAlchemyError,
    TimeoutError as SATimeoutError,
)

DatabaseErrorCategory = Literal[
    "pool_timeout",
    "connection_timeout",
    "statement_timeout",
    "query_cancelled",
    "database_error",
]


def classify_session_exception(exc: Exception) -> DatabaseErrorCategory:
    """Map a database failure to a stable, ops-facing timeout category.

    The returned strings are part of the operational surface (logs and the 503 response body) and
    must not be translated: they classify *why* a request could not get database resources.

    * ``pool_timeout``: the pool was exhausted and no connection became available in time. The
      database itself may be healthy; the workload exceeded the configured capacity.
    * ``connection_timeout``: establishing a new connection or validating an existing one
      (pre-ping) timed out or failed, which usually points at the database or the network.
    * ``statement_timeout``: the connection was acquired but the running query exceeded the
      server-side statement timeout / was cancelled.
    * ``query_cancelled``: the client (or an upstream proxy) disconnected while work was in
      flight.
    * ``database_error``: any other SQLAlchemy-managed failure.
    """

    # SQLAlchemy wraps psycopg2's pool-wait timeout in sqlalchemy.exc.TimeoutError; it is an
    # OperationalError subclass, so the pool check has to come first.
    if isinstance(exc, SATimeoutError):
        return "pool_timeout"

    message = str(exc).lower()
    if isinstance(exc, SQLAlchemyError):
        if isinstance(exc, DBAPIError) and exc.orig is not None:
            orig_message = str(exc.orig).lower()
            orig_class_name = type(exc.orig).__name__.lower()
        else:
            orig_message = ""
            orig_class_name = ""

        # Postgres SQLSTATE 57014 = query_canceled (statement_timeout / manual cancel); psycopg2
        # exposes the code on the wrapped driver exception. Matching the code as well as the
        # message keeps the classification stable across driver wording.
        pg_code = getattr(getattr(exc, "orig", None), "pgcode", None)
        if (
            pg_code == "57014"
            or "statement timeout" in message
            or "canceling statement" in message
            or "querycanceled" in orig_class_name
        ):
            return "statement_timeout"
        if (
            "connection timeout" in message
            or "could not connect" in message
            or "connection refused" in message
            or "server closed the connection" in message
            or (orig_message and "timeout" in orig_message)
        ):
            return "connection_timeout"
        if isinstance(exc, OperationalError):
            return "connection_timeout"
        return "database_error"

    if "cancelled" in message or "client disconnected" in message:
        return "query_cancelled"

    return "database_error"
