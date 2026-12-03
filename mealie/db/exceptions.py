"""Exceptions that connect database resource failures to the HTTP boundary.

SQLAlchemy raises its own error hierarchy (``TimeoutError`` for an exhausted pool,
``OperationalError`` for a dead connection and so on). Routes should not need to know which
driver wording those carry, and the operational dashboards need a stable category rather than a
raw string. :class:`DatabaseUnavailableError` is the single translation point.
"""

from __future__ import annotations

from fastapi import HTTPException, status

from mealie.db.error_classification import DatabaseErrorCategory, classify_session_exception


class DatabaseUnavailableError(HTTPException):
    """Raised when a request cannot obtain or use a database connection.

    ``category`` is one of the stable identifiers produced by
    :func:`mealie.db.error_classification.classify_session_exception` (``pool_timeout``,
    ``connection_timeout``, ``statement_timeout``, ``query_cancelled`` or ``database_error``).
    It is intentionally machine-readable and untranslated.
    """

    def __init__(self, category: DatabaseErrorCategory, detail: str | None = None) -> None:
        self.category = category
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail or "database unavailable",
            headers={"Retry-After": "1"},
        )

    @classmethod
    def from_exception(cls, exc: Exception) -> DatabaseUnavailableError:
        category = classify_session_exception(exc)
        return cls(category=category, detail=f"database unavailable: {category}")
