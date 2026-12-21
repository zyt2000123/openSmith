from __future__ import annotations

from datetime import datetime, timezone

import aiosqlite

from ..utils.cron import next_task_time

# All rows are written with explicit ISO-8601 timestamps by the repositories;
# these fallbacks use the same format so mixed sources never break TEXT ordering.
# Rows left by older ``datetime('now')`` defaults are migrated by
# _normalize_legacy_timestamps on startup.
_ISO_NOW = "strftime('%Y-%m-%dT%H:%M:%f+00:00','now')"

APP_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS agent_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    device TEXT NOT NULL DEFAULT '',
    online INTEGER NOT NULL DEFAULT 1,
    description TEXT NOT NULL DEFAULT '',
    knowledge TEXT NOT NULL DEFAULT '[]',
    environment TEXT NOT NULL DEFAULT '',
    accent TEXT NOT NULL DEFAULT '',
    config_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ({_ISO_NOW}),
    UNIQUE(name, role)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE CASCADE,
    identity_id TEXT,
    model_profile TEXT,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ({_ISO_NOW}),
    context_summary TEXT NOT NULL DEFAULT '',
    context_summary_cutoff INTEGER NOT NULL DEFAULT 0,
    session_kind TEXT NOT NULL DEFAULT 'main' CHECK (session_kind IN ('main', 'side')),
    parent_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    snapshot_cutoff_message_id TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'normal',
    parent_message_id TEXT,
    created_at TEXT NOT NULL DEFAULT ({_ISO_NOW})
);

CREATE INDEX IF NOT EXISTS idx_messages_session
    ON messages(session_id);

-- Token accounting asks "is there a user message between these two instants?"
-- once per candidate usage row.  Without role and created_at in the index that
-- question walks the session's whole transcript instead of seeking a range.
CREATE INDEX IF NOT EXISTS idx_messages_session_role_time
    ON messages(session_id, role, created_at);

CREATE TABLE IF NOT EXISTS auto_tasks (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    trigger_type TEXT NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual', 'cron', 'interval')),
    trigger_config TEXT NOT NULL DEFAULT '',
    instruction TEXT NOT NULL,
    working_dir TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'running', 'completed', 'failed')),
    last_run_at TEXT,
    next_run_at TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    lease_until TEXT,
    lease_token TEXT,
    created_at TEXT NOT NULL DEFAULT ({_ISO_NOW})
);

CREATE TABLE IF NOT EXISTS auto_task_runs (
    id TEXT PRIMARY KEY,
    auto_task_id TEXT NOT NULL REFERENCES auto_tasks(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    output TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT ({_ISO_NOW}),
    finished_at TEXT,
    error TEXT,
    lease_token TEXT,
    entered INTEGER NOT NULL DEFAULT 1,
    delivery_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS token_usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    run_id TEXT,
    source_key TEXT,
    project_name TEXT NOT NULL DEFAULT '',
    project_path TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    total_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    occurred_at TEXT NOT NULL DEFAULT ({_ISO_NOW})
);

CREATE INDEX IF NOT EXISTS idx_token_usage_session_time
    ON token_usage_events(session_id, occurred_at);

CREATE TABLE IF NOT EXISTS observability_trace_cursors (
    run_id TEXT PRIMARY KEY,
    byte_offset INTEGER NOT NULL DEFAULT 0,
    project_path TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL DEFAULT ({_ISO_NOW})
);

CREATE TABLE IF NOT EXISTS llm_generations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT,
    session_id TEXT,
    run_id TEXT,
    purpose TEXT NOT NULL DEFAULT 'other',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    total_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    cache_read_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    reasoning_tokens INTEGER NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    ttft_ms INTEGER,
    total_ms INTEGER NOT NULL DEFAULT 0,
    stream INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    occurred_at TEXT NOT NULL DEFAULT ({_ISO_NOW})
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_llm_generations_source_key
    ON llm_generations(source_key) WHERE source_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_llm_generations_time
    ON llm_generations(occurred_at);

"""


async def _ensure_session_identity_column(db: aiosqlite.Connection) -> None:
    """Add the domain-identity binding to existing single-Smith sessions."""
    async with db.execute("PRAGMA table_info(sessions)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    if "identity_id" not in columns:
        await db.execute("ALTER TABLE sessions ADD COLUMN identity_id TEXT")


async def _ensure_session_context_columns(db: aiosqlite.Connection) -> None:
    async with db.execute("PRAGMA table_info(sessions)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    for name, definition in (
        ("model_profile", "TEXT"),
        ("context_summary", "TEXT NOT NULL DEFAULT ''"),
        ("context_summary_cutoff", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            await db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")


async def _ensure_unique_profile_index(db: aiosqlite.Connection) -> None:
    """Add UNIQUE(name, role) to existing databases, deduplicating first."""
    duplicates = await db.execute_fetchall(
        "SELECT name, role FROM agent_profiles "
        "GROUP BY name, role HAVING COUNT(*) > 1 LIMIT 1"
    )
    if duplicates:
        # Only run the non-idempotent cleanup when there is actually something
        # to remove; on a healthy database this must not touch any rows.
        await db.execute(
            "DELETE FROM agent_profiles WHERE rowid NOT IN "
            "(SELECT MIN(rowid) FROM agent_profiles GROUP BY name, role)"
        )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_profiles_name_role "
        "ON agent_profiles(name, role)"
    )


async def _ensure_auto_task_columns(db: aiosqlite.Connection) -> None:
    """Migrate databases created before execution-scope and lease fields existed."""
    async with db.execute("PRAGMA table_info(auto_tasks)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    for name, definition in (
        # Existing tasks do not have an implicit workspace.  The empty value
        # preserves the row while causing execution to fail closed until a user
        # explicitly updates its working_dir.
        ("working_dir", "TEXT NOT NULL DEFAULT ''"),
        ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("max_retries", "INTEGER NOT NULL DEFAULT 2"),
        ("lease_until", "TEXT"),
        ("lease_token", "TEXT"),
    ):
        if name not in columns:
            await db.execute(f"ALTER TABLE auto_tasks ADD COLUMN {name} {definition}")

    # Old run rows may already have taken action. Only new, explicitly
    # unentered reservations are safe to replay after a crash.
    async with db.execute("PRAGMA table_info(auto_task_runs)") as cur:
        run_columns = {row[1] for row in await cur.fetchall()}
    for name, definition in (
        ("lease_token", "TEXT"),
        ("entered", "INTEGER NOT NULL DEFAULT 1"),
        ("delivery_session_id", "TEXT REFERENCES sessions(id) ON DELETE SET NULL"),
    ):
        if name not in run_columns:
            await db.execute(f"ALTER TABLE auto_task_runs ADD COLUMN {name} {definition}")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_auto_task_runs_lease "
        "ON auto_task_runs(auto_task_id, lease_token)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_auto_task_runs_pending "
        "ON auto_task_runs(finished_at) WHERE delivery_session_id IS NOT NULL"
    )
    # One SQLite statement must retire the lease and its unfinished history,
    # including direct reclaims. Two awaits on the shared connection could
    # otherwise interleave with a new claim or another caller's commit.
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_auto_task_runs_active "
        "ON auto_task_runs(auto_task_id) WHERE status='running'"
    )
    await db.execute("DROP TRIGGER IF EXISTS retire_interrupted_auto_task_runs")
    await db.execute(f"""
        CREATE TRIGGER retire_interrupted_auto_task_runs
        AFTER UPDATE OF status, lease_token ON auto_tasks
        WHEN OLD.status='running' AND (NEW.status!='running' OR OLD.lease_token IS NOT NEW.lease_token)
        BEGIN
            UPDATE auto_task_runs
            SET status='failed', finished_at={_ISO_NOW},
                error=CASE WHEN entered=0 THEN 'interrupted before execution'
                           ELSE 'interrupted by lease loss' END
            WHERE auto_task_id=OLD.id AND status='running';
        END
    """)


async def _ensure_token_usage_columns(db: aiosqlite.Connection) -> None:
    """Add trace-import metadata to databases created before /token existed."""
    async with db.execute("PRAGMA table_info(token_usage_events)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    if "source_key" not in columns:
        await db.execute("ALTER TABLE token_usage_events ADD COLUMN source_key TEXT")
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_token_usage_source_key "
        "ON token_usage_events(source_key) WHERE source_key IS NOT NULL"
    )


async def recover_expired_auto_tasks(
    db: aiosqlite.Connection, now: datetime, *, active_ids: set[str] | None = None,
    only_id: str | None = None,
) -> bool:
    """Recover abandoned work at startup and on polls after a fast restart."""
    cutoff = now.isoformat()
    rows = await db.execute_fetchall(
        "SELECT id, lease_token, trigger_type, trigger_config, next_run_at "
        "FROM auto_tasks WHERE status='running' "
        "AND (lease_until IS NULL OR lease_until <= ?) AND (? IS NULL OR id=?)",
        (cutoff, only_id, only_id),
    )
    for task_id, token, trigger, config, previous in rows:
        # A sleeping process can wake up with a live coroutine and an expired
        # wall-clock lease. Do not let a poll beat its next renewal.
        if active_ids and task_id in active_ids:
            continue
        # An expired run may already have produced side effects or even saved
        # its final output. Skip that slot, preserving future schedule edits.
        next_run = previous
        if previous is not None and previous <= cutoff:
            try:
                next_run = next_task_time(trigger, config, after=now)
            except (ValueError, TypeError, OverflowError):
                next_run = None  # An invalid legacy trigger cannot be scheduled.
        # Match this lease, not a previous invocation of the same task.
        # Legacy runs lack tokens, so retain their conservative slot check.
        # One fenced write also repairs the summary if the worker died after
        # saving output but before advancing run_count/last_run_at.
        await db.execute(
            """
            WITH executed AS (
                SELECT finished_at FROM auto_task_runs
                WHERE auto_task_id=? AND entered=1 AND (
                    lease_token=? OR (lease_token IS NULL AND (status='running' OR finished_at>=?))
                )
                ORDER BY started_at DESC LIMIT 1
            )
            UPDATE auto_tasks SET status='idle', lease_until=NULL, lease_token=NULL,
                next_run_at=CASE WHEN EXISTS (SELECT 1 FROM executed) THEN ? ELSE next_run_at END,
                run_count=run_count + EXISTS (SELECT 1 FROM executed),
                last_run_at=CASE WHEN EXISTS (SELECT 1 FROM executed)
                    THEN COALESCE((SELECT finished_at FROM executed), ?) ELSE last_run_at END,
                retry_count=CASE WHEN EXISTS (SELECT 1 FROM executed) THEN 0 ELSE retry_count END
            WHERE id=? AND status='running' AND lease_token IS ?
              AND (lease_until IS NULL OR lease_until <= ?)
              AND trigger_type=? AND trigger_config=? AND next_run_at IS ?
            """,
            (task_id, token, previous, next_run, cutoff, task_id, token, cutoff, trigger, config, previous),
        )
    return bool(rows)


async def _normalize_legacy_timestamps(db: aiosqlite.Connection) -> None:
    """Convert old ``datetime('now')`` rows (``YYYY-MM-DD HH:MM:SS``) to the same
    ``T``-separated format the repositories write, so TEXT ordering never mixes
    separators.  Idempotent: only rows that still contain a space are touched.
    """
    for table, column in (
        ("sessions", "created_at"),
        ("messages", "created_at"),
        ("auto_tasks", "created_at"),
        ("auto_task_runs", "started_at"),
        ("auto_task_runs", "finished_at"),
        ("token_usage_events", "occurred_at"),
        ("observability_trace_cursors", "updated_at"),
        ("llm_generations", "occurred_at"),
    ):
        await db.execute(
            f"UPDATE {table} SET {column}=replace({column}, ' ', 'T') "
            f"WHERE instr({column}, ' ') > 0"
        )


async def _ensure_session_side_columns(db: aiosqlite.Connection) -> None:
    """Add /side session metadata columns to existing sessions tables."""
    async with db.execute("PRAGMA table_info(sessions)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    for name, definition in (
        ("session_kind", "TEXT NOT NULL DEFAULT 'main'"),
        ("parent_session_id", "TEXT"),
        ("snapshot_cutoff_message_id", "TEXT"),
    ):
        if name not in columns:
            await db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")


async def _ensure_message_steering_columns(db: aiosqlite.Connection) -> None:
    """Add mid-turn steering provenance columns to existing messages tables."""
    async with db.execute("PRAGMA table_info(messages)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    for name, definition in (
        ("kind", "TEXT NOT NULL DEFAULT 'normal'"),
        ("parent_message_id", "TEXT"),
    ):
        if name not in columns:
            await db.execute(f"ALTER TABLE messages ADD COLUMN {name} {definition}")


async def ensure_schema(db: aiosqlite.Connection) -> None:
    await db.executescript(APP_SCHEMA)
    await _ensure_session_identity_column(db)
    await _ensure_session_context_columns(db)
    await _ensure_session_side_columns(db)
    await _ensure_message_steering_columns(db)
    await _ensure_unique_profile_index(db)
    await _ensure_auto_task_columns(db)
    await _ensure_token_usage_columns(db)
    try:
        await _normalize_legacy_timestamps(db)
        await recover_expired_auto_tasks(db, datetime.now(timezone.utc))
        await db.commit()
    except BaseException:
        # Startup owns this connection exclusively until migration succeeds.
        await db.rollback()
        raise
