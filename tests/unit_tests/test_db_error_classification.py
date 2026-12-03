"""Stable category mapping for operational timeout/error classification."""

import pytest
from sqlalchemy.exc import (
    IntegrityError,
    OperationalError,
    TimeoutError as SATimeoutError,
)

from mealie.db.error_classification import classify_session_exception


class _FakePgError(Exception):
    def __init__(self, message: str, pgcode: str | None = None):
        super().__init__(message)
        self.pgcode = pgcode


def test_pool_timeout_is_classified_first():
    # SATimeoutError subclasses OperationalError, so ordering matters.
    exc = SATimeoutError("QueuePool limit reached")
    assert classify_session_exception(exc) == "pool_timeout"


def test_statement_timeout_by_pgcode():
    orig = _FakePgError("canceling statement due to statement timeout", pgcode="57014")
    exc = OperationalError("SELECT 1", {}, orig)
    assert classify_session_exception(exc) == "statement_timeout"


def test_statement_timeout_by_message():
    orig = _FakePgError("canceling statement due to statement timeout")
    exc = OperationalError("SELECT 1", {}, orig)
    assert classify_session_exception(exc) == "statement_timeout"


def test_connection_refused_is_connection_timeout():
    orig = _FakePgError("connection refused")
    exc = OperationalError("SELECT 1", {}, orig)
    assert classify_session_exception(exc) == "connection_timeout"


def test_server_closed_connection_is_connection_timeout():
    orig = _FakePgError("server closed the connection unexpectedly")
    exc = OperationalError("SELECT 1", {}, orig)
    assert classify_session_exception(exc) == "connection_timeout"


def test_generic_operational_error_is_connection_timeout():
    exc = OperationalError("SELECT 1", {}, Exception("boom"))
    assert classify_session_exception(exc) == "connection_timeout"


def test_integrity_error_is_database_error_not_operational():
    exc = IntegrityError("INSERT", {}, Exception("unique violation"))
    assert classify_session_exception(exc) == "database_error"


def test_client_cancellation_is_query_cancelled():
    exc = RuntimeError("client disconnected: request cancelled")
    assert classify_session_exception(exc) == "query_cancelled"


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (SATimeoutError("pool"), "pool_timeout"),
        (OperationalError("q", {}, _FakePgError("could not connect to server")), "connection_timeout"),
        (IntegrityError("q", {}, Exception("x")), "database_error"),
        (RuntimeError("something else"), "database_error"),
    ],
)
def test_classification_matrix(exc, expected):
    assert classify_session_exception(exc) == expected
