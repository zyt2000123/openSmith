from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

import aiosqlite

from common.database import dedicated_connection, get_db

from .schema import ensure_schema

_initialized_db: aiosqlite.Connection | None = None
# The schema lock is (re)created for each connection lifecycle. An asyncio.Lock
# is bound to the event loop that first awaits it, so after close_db/reconnect
# (or a runtime path change) a lock held over a dead loop would raise on use.
_schema_lock: asyncio.Lock | None = None
_schema_lock_connection: aiosqlite.Connection | None = None


async def get_app_db() -> aiosqlite.Connection:
    global _initialized_db, _schema_lock, _schema_lock_connection
    db = await get_db()
    if _initialized_db is not db:
        # Double-checked locking: ensure_schema runs startup cleanup (e.g. the
        # agent_profiles de-duplication) which must not race under concurrent
        # first access. Recreate the lock when the guarded connection changed.
        if _schema_lock is None or _schema_lock_connection is not db:
            _schema_lock = asyncio.Lock()
            _schema_lock_connection = db
        async with _schema_lock:
            if _initialized_db is not db:
                await ensure_schema(db)
                _initialized_db = db
    return db


@lru_cache(maxsize=1)
def _write_slot(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    # An asyncio.Lock binds to the first loop that needs to wait on it.
    # Do not carry a contended lock into a new application lifespan.
    return asyncio.Lock()


def message_write_slot() -> asyncio.Lock:
    """FIFO admission between local message writers and estimate batches.

    SQLite still arbitrates other connections/processes. A queued user message
    wins the next local slot without polling or delaying an idle backfill.
    """
    return _write_slot(asyncio.get_running_loop())


@asynccontextmanager
async def task_transaction() -> AsyncIterator[aiosqlite.Connection]:
    """Short private write transaction; never commit/rollback another request."""
    await get_app_db()  # Ensure the directory and schema exist before opening.
    async with dedicated_connection(initialized=True) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
