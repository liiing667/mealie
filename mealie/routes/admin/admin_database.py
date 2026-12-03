"""Operational endpoints for database reachability and connection-pool state."""

from time import perf_counter

from fastapi import APIRouter
from sqlalchemy import text

from mealie.core.config import get_app_settings
from mealie.db.db_setup import DB_POOL_TIMEOUT, engine
from mealie.db.error_classification import classify_session_exception
from mealie.db.exceptions import DatabaseUnavailableError
from mealie.routes._base import BaseAdminController, controller
from mealie.schema.admin import DatabaseHealth, DatabasePoolStatus

router = APIRouter(prefix="/database")


def _pool_status() -> DatabasePoolStatus:
    pool = engine.pool
    # Prefer SQLAlchemy 2.0's public Pool.status() snapshot. It reports the current idle
    # connection count, checked-out count, overflow count and (for QueuePool) the configured
    # pool size and overflow budget. Older pools and SQLite's lightweight pools do not implement
    # every field, so the guarded method-based access below remains as the fallback.
    status = getattr(pool, "status", None)
    snapshot = status() if callable(status) else None

    def _snapshot_value(name: str, fallback: int) -> int:
        return getattr(snapshot, name, fallback) if snapshot is not None else fallback

    timeout = getattr(pool, "_timeout", None) or DB_POOL_TIMEOUT
    return DatabasePoolStatus(
        database=get_app_settings().DB_ENGINE,
        pool_size=_snapshot_value("pool_size", getattr(getattr(pool, "_pool", None), "maxsize", 0)),
        max_overflow=_snapshot_value("max_overflow", getattr(pool, "_max_overflow", 0)),
        checked_in=_snapshot_value("checked_in", getattr(pool, "size", lambda: 0)()),
        checked_out=_snapshot_value("checked_out", getattr(pool, "checkedout", lambda: 0)()),
        overflow=_snapshot_value("overflow", getattr(pool, "overflow", lambda: 0)()),
        invalid=_snapshot_value("invalid", getattr(pool, "invalid", lambda: 0)()),
        timeout=timeout,
    )


@controller(router)
class AdminDatabaseController(BaseAdminController):
    @router.get("/pool", response_model=DatabasePoolStatus)
    def get_pool_status(self):
        """Report the current worker's connection-pool occupancy without borrowing a connection."""

        return _pool_status()

    @router.get("/health", response_model=DatabaseHealth)
    def check_database_health(self):
        """Execute a trivial query so the check covers acquisition, pre-ping and round-trip time."""

        database = self.settings.DB_ENGINE
        start = perf_counter()
        try:
            # A fresh, immediately committed transaction: it borrows a connection only for the
            # duration of the SELECT, mirroring the lazy lifecycle used by every other request.
            self.session.execute(text("SELECT 1"))
            self.session.commit()
        except Exception as e:
            category = classify_session_exception(e)
            raise DatabaseUnavailableError(category=category) from e

        return DatabaseHealth(
            status="healthy",
            database=database,
            latency_ms=round((perf_counter() - start) * 1000, 3),
        )
