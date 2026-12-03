"""Engine/pool construction guarantees shared by SQLite and Postgres configurations."""

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool, SingletonThreadPool

from mealie.db import db_setup


def test_sqlite_engine_keeps_its_default_pool_and_ignores_queue_kwargs():
    # SQLite must not be handed QueuePool-only arguments: its file/in-memory pools don't accept
    # pool_size/overflow and SQLAlchemy raises at construction time if they are forwarded.
    factory, engine = db_setup.sql_global_init("sqlite://")
    try:
        assert not isinstance(engine.pool, QueuePool)
        assert isinstance(engine.pool, SingletonThreadPool)
        # The managed session class is bound regardless of the driver.
        assert factory.class_ is db_setup.ManagedSession
    finally:
        engine.dispose()


def test_postgres_style_url_builds_a_bounded_lifo_queue_pool():
    # A non-sqlite URL exercises the QueuePool branch without needing a live Postgres server;
    # create_engine only dials the driver lazily on first connect.
    factory, engine = db_setup.sql_global_init(
        "postgresql+psycopg2://user:pass@localhost:5432/mealie"
    )
    try:
        pool = engine.pool
        assert isinstance(pool, QueuePool)
        assert pool._use_lifo is True
        assert pool._timeout == db_setup.DB_POOL_TIMEOUT
        assert pool._max_overflow == db_setup.DB_MAX_OVERFLOW
        assert factory.class_ is db_setup.ManagedSession
    finally:
        engine.dispose()


def test_pre_ping_is_enabled_for_every_driver():
    _factory, engine = db_setup.sql_global_init("sqlite://")
    try:
        # SQLAlchemy stores the pre-ping flag on every Pool instance.
        assert engine.pool._pre_ping is True
    finally:
        engine.dispose()


def test_lifo_reuses_the_most_recently_returned_connection():
    # The deterministic half of the fairness design: with use_lifo, an idle connection returned
    # to the pool jumps to the front of the deque, so the next checkout reuses it rather than an
    # older idle connection. We tag the underlying DBAPI connections to observe reuse order
    # without involving non-deterministic blocked-waiter scheduling.
    engine = create_engine(
        "sqlite://",
        future=True,
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        use_lifo=True,
        connect_args={"check_same_thread": False},
    )
    try:
        # Borrow both connections so the pool reaches its steady-state size of two.
        conn_a = engine.connect()
        conn_b = engine.connect()
        id_a = id(conn_a.connection)
        id_b = id(conn_b.connection)

        # Return them in order a, then b. Under LIFO, b is now at the front of the idle deque.
        conn_a.close()
        conn_b.close()

        reused = engine.connect()
        try:
            # A simple round-trip proves the reused connection is live after the pool cycle.
            assert reused.execute(text("SELECT 1")).scalar_one() == 1
            assert id(reused.connection) == id_b
            assert id_b != id_a
        finally:
            reused.close()
    finally:
        engine.dispose()


def test_fifo_contrast_reuses_the_oldest_returned_connection():
    # Control case proving the LIFO test reflects a real ordering difference.
    engine = create_engine(
        "sqlite://",
        future=True,
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        use_lifo=False,
        connect_args={"check_same_thread": False},
    )
    try:
        conn_a = engine.connect()
        conn_b = engine.connect()
        id_a = id(conn_a.connection)

        conn_a.close()
        conn_b.close()

        reused = engine.connect()
        try:
            assert reused.execute(text("SELECT 1")).scalar_one() == 1
            # FIFO keeps the first-returned connection (a) at the front.
            assert id(reused.connection) == id_a
        finally:
            reused.close()
    finally:
        engine.dispose()
