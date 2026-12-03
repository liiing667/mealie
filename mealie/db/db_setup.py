from collections.abc import Generator
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.event import listens_for
from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.session import Session

from mealie.core.config import get_app_settings
from mealie.db.exceptions import DatabaseUnavailableError

settings = get_app_settings()

# A bounded wait keeps pool exhaustion from hanging a worker indefinitely. QueuePool's default
# (30s) is longer than most front-end/proxy timeouts, so by the time the error surfaced the caller
# was usually already gone. The exception raised on expiry is preserved separately (see
# ``classify_session_exception``) so the ops-facing surface can distinguish pool timeouts from
# statement/connection timeouts.
DB_POOL_TIMEOUT = 10

# QueuePool defaults to 5 pooled connections plus up to 10 temporary ones. Keeping the same shape
# while naming the knobs makes pool behavior explicit and tunable in tests without env vars.
DB_POOL_SIZE = 5
DB_MAX_OVERFLOW = 10


@listens_for(Engine, "connect")
def set_sqlite_pragma_journal_wal(dbapi_connection, connection_record):
    """
    Automatically enables SQLite's WAL journal mode if the setting is activated.

    This is a persistent setting, so turning it off down the line doesn't revert back to the original journal mode.

    Write-Ahead-Log enables sqlite to be used concurrently by multiple readers and writers (writes still happen
    sequentially).
    """
    global settings
    if settings.DB_ENGINE != "sqlite" or not settings.SQLITE_MIGRATE_JOURNAL_WAL:
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()


@listens_for(Engine, "connect")
def set_sqlite_pragma_testing(dbapi_connection, connection_record):
    """Trades durability for speed against the disposable test database."""

    global settings
    if not settings.TESTING or settings.DB_ENGINE != "sqlite":
        return

    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA synchronous=OFF")
    if not settings.SQLITE_MIGRATE_JOURNAL_WAL:
        cursor.execute("PRAGMA journal_mode=MEMORY")
    cursor.close()


def sql_global_init(db_url: str):
    connect_args = {}
    if "sqlite" in db_url:
        connect_args["check_same_thread"] = False

    engine_kwargs: dict[str, object] = {
        "echo": False,
        "connect_args": connect_args,
        # pool_pre_ping discards connections the server already closed (restart, OOM kill,
        # network blip) instead of handing a dead transaction state to the next worker.
        "pool_pre_ping": True,
        "future": True,
    }

    if "sqlite" not in db_url:
        # SQLite's default pool (SingletonThreadPool/NullPool for :memory:) ignores these
        # arguments, so they are only applied to server-side databases such as Postgres.
        engine_kwargs.update(
            pool_size=DB_POOL_SIZE,
            max_overflow=DB_MAX_OVERFLOW,
            pool_timeout=DB_POOL_TIMEOUT,
            # LIFO hands a freshly returned connection to the most recent waiter instead of the
            # request that has held the oldest idle connection. When the pool recovers after
            # exhaustion, recovered transaction resources are reused from the front of the idle
            # deque rather than being pinned behind connections that have been parked the longest
            # (e.g. behind a slow query). Combined with the bounded pool_timeout, a request whose
            # deadline passed or whose client disconnected is dropped from the wait instead of
            # holding a slot for its full remaining lifetime, so fresh traffic is served first.
            use_lifo=True,
        )

    engine = sa.create_engine(db_url, **engine_kwargs)

    SessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=engine,
        future=True,
        class_=ManagedSession,
    )

    return SessionLocal, engine


class ManagedSession(Session):
    """A session that only borrows a connection for the duration of a unit of work.

    Constructing a plain ``Session`` is cheap and does not touch the pool: SQLAlchemy opens the
    underlying transaction lazily on first SQL execution. Historically, once a request ran its
    first query (authentication alone runs several) the connection stayed in
    ``idle in transaction`` for the rest of the request - including time spent parsing uploads,
    calling external services or simply waiting behind slow endpoints. Under concurrency that
    drains the Postgres pool even though most holders are doing no database work.

    This subclass closes every transaction as soon as the unit of work finishes:

    * ``commit()`` keeps the existing "write boundary" semantics repositories already rely on and
      additionally releases the connection back to the pool immediately.
    * ``rollback()`` likewise releases the connection, so a failed request never leaves an open
      transaction or a borrowed connection behind.
    * Read-only work that never calls commit/rollback is cleaned up at request teardown via
      ``close()``.

    A new transaction is opened transparently on the next query, so normal read and write results
    are unchanged.
    """

    def commit(self) -> None:
        # In SQLAlchemy 2.x a successful commit ends the transaction and, once no nested
        # transaction remains, returns the connection to the pool. We additionally call close()
        # when no new transaction was begun so the release is unconditional - even for sessions
        # that never executed SQL - and any detached state cannot be mistaken for a live
        # transaction by the next user of the session object.
        super().commit()
        if self.get_transaction() is None:
            self.close()

    def rollback(self) -> None:
        super().rollback()
        if self.get_transaction() is None:
            self.close()

    def close(self) -> None:
        # close() rolls back any pending transaction first, so a client cancellation or an
        # unhandled exception cannot leak an idle-in-transaction connection.
        super().close()


SessionLocal, engine = sql_global_init(settings.DB_URL)  # type: ignore


@contextmanager
def session_context() -> Generator[Session]:
    """
    session_context() provides a managed session to the database that is automatically
    closed when the context is exited. This is the preferred method of accessing the
    database.

    Note: use `generate_session` when using the `Depends` function from FastAPI
    """
    global SessionLocal
    sess = SessionLocal()
    try:
        yield sess
    finally:
        sess.close()


def generate_session() -> Generator[Session]:
    """
    WARNING: This function should _only_ be called when used with
    using the `Depends` function from FastAPI. This function will leak
    sessions if used outside of the context of a request.

    Use `with_session` instead. That function will allow you to use the
    session within a context manager
    """
    global SessionLocal
    db = SessionLocal()
    resource_failure: SATimeoutError | OperationalError | None = None
    try:
        yield db
    except (SATimeoutError, OperationalError) as e:
        # Resource failures - an exhausted pool, an unreachable database or a statement that
        # exceeded the server-side timeout - are operational conditions, not request defects:
        # they map to a classified 503 instead of an unclassified 500. Data errors such as
        # IntegrityError deliberately propagate untouched so handlers can return 409/400.
        # Remember the failure; the shared finally guarantees rollback + close so a failed
        # request never leaves an idle-in-transaction connection or a dangling checkout.
        resource_failure = e
    finally:
        if resource_failure is not None:
            db.rollback()
        db.close()

    if resource_failure is not None:
        raise DatabaseUnavailableError.from_exception(resource_failure) from resource_failure
