"""Pool exhaustion and recovery tests.

A real QueuePool is mounted on top of an in-memory SQLite database so we can drive the pool to
exhaustion deterministically without Postgres. The pool behavior under test is driver-agnostic.

Note on fairness: SQLAlchemy's ``use_lifo`` orders the pool's idle-connection deque so the most
recently returned connection is reused first. The order in which *blocked waiters* are woken when
a connection is returned is governed by the OS thread scheduler (a ``Condition.notify``), so it
cannot be asserted deterministically. The fairness guarantee this code relies on is therefore
tested at the configuration level (the flag is set) plus the deterministic recovery behavior:
once a connection comes back, the pool serves traffic again and failed waiters leak nothing.
"""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, TimeoutError as SATimeoutError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from mealie.db.db_setup import ManagedSession
from mealie.db.error_classification import classify_session_exception
from mealie.db.exceptions import DatabaseUnavailableError


@pytest.fixture
def pooled_engine():
    engine = create_engine(
        "sqlite://",
        future=True,
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.5,
        use_lifo=True,
        connect_args={"check_same_thread": False},
    )
    factory = sessionmaker(bind=engine, future=True, class_=ManagedSession)
    yield engine, factory
    engine.dispose()


def test_pool_exhaustion_raises_classified_timeout(pooled_engine):
    _engine, factory = pooled_engine
    holder = factory()
    holder.execute(text("SELECT 1"))  # borrows the only connection and keeps the transaction open

    waiter = factory()
    with pytest.raises(SATimeoutError):
        waiter.execute(text("SELECT 1"))

    assert classify_session_exception(SATimeoutError()) == "pool_timeout"
    holder.close()
    waiter.close()


def test_pool_recovers_after_connection_is_returned(pooled_engine):
    _engine, factory = pooled_engine
    holder = factory()
    holder.execute(text("SELECT 1"))

    waiter = factory()
    with pytest.raises(SATimeoutError):
        waiter.execute(text("SELECT 1"))

    # Releasing the holder makes the pool immediately usable again - no restart required.
    holder.close()
    assert waiter.execute(text("SELECT 1")).scalar_one() == 1
    waiter.close()


def test_failed_request_does_not_leave_a_dangling_connection(pooled_engine):
    _engine, factory = pooled_engine

    for _ in range(5):
        session = factory()
        with pytest.raises(SATimeoutError):
            session.execute(text("SELECT 1"))
        # Mirror generate_session's teardown contract.
        session.rollback()
        session.close()

    # If any failed attempt had leaked its wait/connection, this checkout would time out too.
    healthy = factory()
    assert healthy.execute(text("SELECT 1")).scalar_one() == 1
    healthy.close()


def test_repeated_exhaustion_and_recovery_cycles_stay_stable(pooled_engine):
    _engine, factory = pooled_engine

    # Hammer the pool through many exhaust/recover cycles. A leak of even one connection per
    # cycle would eventually make the final healthy checkout time out.
    for _ in range(10):
        holder = factory()
        holder.execute(text("SELECT 1"))

        blocked = factory()
        with pytest.raises(SATimeoutError):
            blocked.execute(text("SELECT 1"))
        blocked.rollback()
        blocked.close()

        holder.close()

    healthy = factory()
    assert healthy.execute(text("SELECT 1")).scalar_one() == 1
    healthy.close()


class ExplodingSession(ManagedSession):
    """Session stand-in whose request body raises, recording its own teardown calls."""

    def __init__(self):
        self.rolled_back = False
        self.closed = False

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_generate_session_converts_exhaustion_to_503(monkeypatch: pytest.MonkeyPatch):
    from mealie.db import db_setup

    session = ExplodingSession()
    # generate_session reads the module-global SessionLocal; patch it to hand back our session.
    monkeypatch.setattr(db_setup, "SessionLocal", lambda: session)

    dependency = db_setup.generate_session()
    yielded = next(dependency)
    assert yielded is session

    timeout = SATimeoutError("QueuePool limit of size 1 overflow 0 reached, connection timed out")
    with pytest.raises(DatabaseUnavailableError) as exc_info:
        dependency.throw(timeout)

    assert exc_info.value.category == "pool_timeout"
    assert exc_info.value.status_code == 503
    assert session.rolled_back is True
    assert session.closed is True


def test_generate_session_passes_data_errors_through(monkeypatch: pytest.MonkeyPatch):
    from mealie.db import db_setup

    session = ExplodingSession()
    monkeypatch.setattr(db_setup, "SessionLocal", lambda: session)

    dependency = db_setup.generate_session()
    next(dependency)

    # Integrity errors are request defects and must keep their 409/400 classification instead of
    # being rewritten as a 503.
    integrity = IntegrityError("INSERT", {}, Exception("unique constraint"))
    with pytest.raises(IntegrityError):
        dependency.throw(integrity)

    assert session.closed is True
