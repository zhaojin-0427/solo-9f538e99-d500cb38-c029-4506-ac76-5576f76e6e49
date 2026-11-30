"""SQLite engine / session management.

Concurrency model
-----------------
The claim and borrow endpoints run a read-check-write critical section
(read current claims/borrows, validate, insert). To keep that section
serializable — also across multiple processes sharing the same SQLite
file — every transaction is started as ``BEGIN IMMEDIATE``: the SQLite
write lock is taken up front (file-level, hence process-independent) and
concurrent writers wait up to ``busy_timeout`` instead of failing with
``database is locked``. The result of concurrent requests is therefore
always equivalent to some serial, one-by-one execution order.
"""
from __future__ import annotations

import os
import time

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

DB_PATH = os.environ.get("MIC_DB_PATH", "/workspace/data/mics.db")
DB_URL = os.environ.get("MIC_DB_URL", f"sqlite:///{DB_PATH}")

IS_SQLITE = DB_URL.startswith("sqlite")

# check_same_thread=False: FastAPI handlers run on a threadpool; the short,
# request-scoped sessions keep actual concurrent writes serialized by SQLite.
connect_args = {"check_same_thread": False} if IS_SQLITE else {}
engine = create_engine(DB_URL, connect_args=connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


if IS_SQLITE:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, connection_record):
        # busy_timeout: contending writers wait up to 30 s instead of
        # surfacing "database is locked". WAL + NORMAL sync give readers a
        # consistent snapshot without blocking the single writer.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout = 30000")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_immediate(conn):
        # Replace SQLAlchemy's default deferred BEGIN with BEGIN IMMEDIATE so
        # the write lock is acquired when the transaction starts, not at the
        # first INSERT. This serializes the read-check-write sections of the
        # claim/borrow endpoints across threads and processes.
        conn.exec_driver_sql("BEGIN IMMEDIATE")


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    from app import models  # noqa: F401  (register tables on Base.metadata)

    # Several processes sharing one volume may race to create the schema on
    # startup; a concurrent CREATE TABLE is harmless, so retry briefly.
    last_exc: Exception | None = None
    for _ in range(10):
        try:
            Base.metadata.create_all(bind=engine)
            return
        except OperationalError as exc:  # e.g. "already exists" / "locked"
            last_exc = exc
            time.sleep(0.2)
    raise last_exc  # type: ignore[misc]
