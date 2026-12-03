"""Tests for lazy connection acquisition and prompt release of request-scoped sessions.

These tests exercise ``ManagedSession`` directly against an in-memory SQLite engine. SQLite uses
the same SQLAlchemy session/transaction machinery as Postgres, so the lifecycle guarantees under
test (lazy acquisition, release on commit/rollback/close, reuse after release) hold for both
drivers; only the pool implementation differs.
"""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mealie.db.db_setup import ManagedSession


@pytest.fixture
def session_factory():
    # StaticPool keeps one shared connection, so in-memory tables survive across sessions and
    # connection release/re-acquisition can be asserted deterministically.
    engine = create_engine(
        "sqlite://",
        future=True,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = sessionmaker(bind=engine, future=True, class_=ManagedSession)
    yield factory
    engine.dispose()


def test_session_construction_does_not_borrow_a_connection(session_factory):
    # The whole point of lazy acquisition: merely creating (and tearing down) a session that
    # never executes SQL must not touch the pool.
    session = session_factory()
    assert session.get_transaction() is None
    session.close()
    assert session.get_transaction() is None


def test_connection_is_released_after_commit(session_factory):
    session = session_factory()
    assert session.get_transaction() is None

    session.execute(text("SELECT 1"))
    assert session.get_transaction() is not None

    session.commit()
    # commit() closes the transaction and returns the connection; the session stays reusable.
    assert session.get_transaction() is None

    # A subsequent unit of work starts a fresh transaction without manual reconfiguration.
    result = session.execute(text("SELECT 1")).scalar_one()
    assert result == 1
    session.close()


def test_connection_is_released_after_rollback(session_factory):
    session = session_factory()
    session.execute(text("SELECT 1"))
    assert session.get_transaction() is not None

    session.rollback()
    assert session.get_transaction() is None

    # The session remains usable after rollback-driven release.
    assert session.execute(text("SELECT 1")).scalar_one() == 1
    session.close()


def test_close_rolls_back_pending_transaction(session_factory):
    session = session_factory()
    session.execute(text("CREATE TABLE things (id INTEGER PRIMARY KEY)"))
    session.commit()

    session.execute(text("INSERT INTO things (id) VALUES (1)"))
    # No commit: close() must roll the pending write back rather than leak the transaction.
    session.close()

    fresh = session_factory()
    assert fresh.execute(text("SELECT count(*) FROM things")).scalar_one() == 0
    fresh.close()


def test_write_visibility_is_unchanged(session_factory):
    session = session_factory()
    session.execute(text("CREATE TABLE things (id INTEGER PRIMARY KEY, label TEXT)"))
    session.execute(text("INSERT INTO things (id, label) VALUES (1, 'one')"))
    session.commit()

    rows = session.execute(text("SELECT label FROM things ORDER BY id")).scalars().all()
    assert rows == ["one"]
    session.close()


def test_nested_transaction_is_not_force_closed(session_factory):
    session = session_factory()
    session.execute(text("SELECT 1"))
    nested = session.begin_nested()
    nested.rollback()
    # Rolling back just the savepoint leaves the outer transaction intact, matching stock
    # SQLAlchemy semantics: the forced close must only run once no transaction remains at all.
    assert not nested.is_active
    assert session.get_transaction() is not None
    session.close()
