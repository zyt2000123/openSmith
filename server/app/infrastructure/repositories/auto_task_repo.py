from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import aiosqlite

from ..database import get_app_db, message_write_slot, task_transaction
from ..schema import recover_expired_auto_tasks


# A data directory has one server. Track reservations across per-request
# repository instances, including the window before a detached job starts.
ACTIVE_TASK_IDS: set[str] = set()
PLAN_FIELDS = ("trigger_type", "trigger_config", "next_run_at", "instruction", "working_dir", "enabled")
_POLICY_FIELDS = (*PLAN_FIELDS, "max_retries", "retry_count")
_PLAN_MATCH = "".join(f" AND {field} IS ?" for field in _POLICY_FIELDS)

# Scheduling columns that are meaningfully empty; everything else keeps its
# value when a caller passes None, so a partial update cannot null a NOT NULL
# column such as title or instruction.
_NULLABLE_FIELDS = frozenset({"last_run_at", "next_run_at", "lease_until", "lease_token"})


class AutoTaskRepo:

    # ── auto_tasks CRUD ──

    async def create(self, agent_id: str, data: dict) -> dict:
        tid = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).isoformat()
        async with task_transaction() as db:
            await db.execute(
                "INSERT INTO auto_tasks "
                "(id, agent_id, title, description, trigger_type, trigger_config, "
                "instruction, working_dir, enabled, status, next_run_at, run_count, "
                "retry_count, "
                "max_retries, lease_until, lease_token, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    agent_id,
                    data["title"],
                    data.get("description", ""),
                    data.get("trigger_type", "manual"),
                    data.get("trigger_config", ""),
                    data["instruction"],
                    data["working_dir"],
                    int(data.get("enabled", True)),
                    "idle",
                    data.get("next_run_at"),
                    0,
                    int(data.get("retry_count", 0)),
                    int(data.get("max_retries", 2)),
                    data.get("lease_until"),
                    data.get("lease_token"),
                    now,
                ),
            )
        row = await self.get(tid)
        if row is None:
            raise RuntimeError(f"Inserted auto task {tid!r} but could not re-fetch it")
        return row

    async def get(self, task_id: str) -> dict | None:
        db = await get_app_db()
        rows = await db.execute_fetchall(
            "SELECT * FROM auto_tasks WHERE id=?", (task_id,)
        )
        if not rows:
            return None
        return self._row_to_dict(rows[0])

    async def list_by_agent(self, agent_id: str) -> list[dict]:
        db = await get_app_db()
        rows = await db.execute_fetchall(
            "SELECT * FROM auto_tasks WHERE agent_id=? ORDER BY created_at DESC",
            (agent_id,),
        )
        return [self._row_to_dict(r) for r in rows]

    async def update(
        self, task_id: str, updates: dict, *, expected: dict | None = None,
    ) -> dict | None:
        existing = expected if expected is not None else await self.get(task_id)
        if existing is None:
            return None

        set_parts: list[str] = []
        params: list = []

        for field in (
            "title", "description", "trigger_type", "trigger_config",
            "instruction", "working_dir", "status", "last_run_at", "next_run_at",
            "retry_count", "max_retries", "lease_until", "lease_token",
        ):
            if field not in updates:
                continue
            # A caller that omits a key means "leave it"; one that passes None
            # for a nullable scheduling column means "clear it".  Collapsing
            # those two left a task switched to `manual` still carrying its old
            # next_run_at, and list_due_tasks does not filter on trigger_type —
            # so the scheduler ran it once more after the user disabled it.
            if updates[field] is None and field not in _NULLABLE_FIELDS:
                continue
            set_parts.append(f"{field}=?")
            params.append(updates[field])

        if "enabled" in updates and updates["enabled"] is not None:
            set_parts.append("enabled=?")
            params.append(int(updates["enabled"]))

        if "run_count" in updates and updates["run_count"] is not None:
            set_parts.append("run_count=?")
            params.append(updates["run_count"])

        if not set_parts:
            return existing

        params.append(task_id)
        statement = f"UPDATE auto_tasks SET {', '.join(set_parts)} WHERE id=?"
        if expected is not None:
            statement += _PLAN_MATCH
            params.extend(expected[field] for field in _POLICY_FIELDS)
        async with task_transaction() as db:
            changed = await db.execute(statement, params)
            if not changed.rowcount:
                return None
            (saved,) = await db.execute_fetchall("SELECT * FROM auto_tasks WHERE id=?", (task_id,))
            return self._row_to_dict(saved)

    async def delete(self, task_id: str) -> bool:
        # ON DELETE CASCADE would otherwise discard the only copy of an
        # undelivered result, or remove a run out from under the engine.
        async with task_transaction() as db:
            cursor = await db.execute(
                "DELETE FROM auto_tasks WHERE id=? AND status!='running' AND NOT EXISTS "
                "(SELECT 1 FROM auto_task_runs WHERE auto_task_id=? AND delivery_session_id IS NOT NULL)",
                (task_id, task_id),
            )
            return cursor.rowcount == 1

    async def claim_running(self, task_id: str, *, due_at: str | None = None) -> str | None:
        """Claim a task with an expiring, owner-bound execution lease."""
        if task_id in ACTIVE_TASK_IDS:
            return None
        async with task_transaction() as db:
            return await self._claim(db, task_id, due_at)

    async def claim_for_run(
        self, task: dict, *, due_at: str | None,
    ) -> tuple[dict, str, dict] | None:
        """Claim, freeze the current configuration and reserve a run atomically."""
        async with task_transaction() as db:
            if due_at is None:
                # Reconcile the prior result before replacing an orphaned
                # lease on an explicit run, including after a fast restart.
                await recover_expired_auto_tasks(db, datetime.now(timezone.utc), only_id=task["id"])
            token = await self._claim(db, task["id"], due_at)
            if token is None:
                return None
            (row,) = await db.execute_fetchall("SELECT * FROM auto_tasks WHERE id=?", (task["id"],))
            run = await self._insert_run(db, task["id"], token, entered=False)
            if not run:
                raise RuntimeError("Could not reserve auto task run")
            return self._row_to_dict(row), token, run

    @staticmethod
    async def _claim(db: aiosqlite.Connection, task_id: str, due_at: str | None) -> str | None:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        lease_until = (now + timedelta(minutes=15)).isoformat()
        lease_token = uuid.uuid4().hex
        statement = "UPDATE auto_tasks SET status='running', lease_until=?, lease_token=? WHERE id=? "
        params = (lease_until, lease_token, task_id, now_text)
        if due_at is None:
            # An explicit trigger may replace a dead lease immediately.
            statement += "AND (status != 'running' OR lease_until IS NULL OR lease_until <= ?)"
        else:
            # A poll snapshot may predate recovery, a manual run or an edit.
            statement += (
                "AND status != 'running' AND enabled=1 AND trigger_type != 'manual' "
                "AND next_run_at <= ? AND next_run_at=?"
            )
            params += (due_at,)
        cursor = await db.execute(statement, params)
        return lease_token if cursor.rowcount == 1 else None

    async def renew_lease(self, task_id: str, lease_token: str) -> bool:
        """Extend a live lease only when this worker still owns it."""
        lease_until = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        async with task_transaction() as db:
            cursor = await db.execute(
                "UPDATE auto_tasks SET lease_until=? "
                "WHERE id=? AND status='running' AND lease_token=?",
                (lease_until, task_id, lease_token),
            )
            return cursor.rowcount == 1

    async def finish_task(
        self,
        task_id: str,
        status: str,
        next_run_at: str | None,
        lease_token: str,
        *,
        retry_count: int | None = None,
        expected: dict | None = None,
    ) -> bool:
        """Compare schedule and retry policy as well as ownership at write time."""
        now = datetime.now(timezone.utc).isoformat()
        statement = (
            "UPDATE auto_tasks SET status=?, last_run_at=?, next_run_at=?, retry_count=COALESCE(?, retry_count), "
            "lease_until=NULL, lease_token=NULL, run_count = run_count + 1 "
            "WHERE id=? AND status='running' AND lease_token=?"
        )
        params = (status, now, next_run_at, retry_count, task_id, lease_token)
        if expected is not None:
            statement += _PLAN_MATCH
            params += tuple(expected[field] for field in _POLICY_FIELDS)
        async with task_transaction() as db:
            cursor = await db.execute(statement, params)
            return cursor.rowcount == 1

    async def list_due_tasks(self) -> list[dict]:
        """Retire expired leases even for manual or disabled tasks before polling."""
        db = await get_app_db()
        now = datetime.now(timezone.utc)
        if await db.execute_fetchall(
            "SELECT 1 FROM auto_tasks WHERE status='running' "
            "AND (lease_until IS NULL OR lease_until <= ?) LIMIT 1", (now.isoformat(),),
        ):
            async with task_transaction() as writer:
                await recover_expired_auto_tasks(writer, now, active_ids=ACTIVE_TASK_IDS)
        rows = await db.execute_fetchall(
            "SELECT * FROM auto_tasks "
            "WHERE enabled=1 AND status != 'running' AND trigger_type != 'manual' AND next_run_at <= ? "
            "ORDER BY next_run_at, created_at, id",
            (now.isoformat(),),
        )
        return [self._row_to_dict(r) for r in rows]

    # ── auto_task_runs CRUD ──

    async def create_run(self, auto_task_id: str, *, lease_token: str | None = None) -> dict | None:
        async with task_transaction() as db:
            return await self._insert_run(db, auto_task_id, lease_token, entered=True)

    @staticmethod
    async def _insert_run(
        db: aiosqlite.Connection, auto_task_id: str, lease_token: str | None, *, entered: bool,
    ) -> dict | None:
        rid = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).isoformat()
        # A paused worker may have lost the lease between claim and insert.
        cursor = await db.execute(
            "INSERT INTO auto_task_runs (id, auto_task_id, status, output, started_at, lease_token, entered) "
            "SELECT ?, id, 'running', '', ?, lease_token, ? FROM auto_tasks "
            "WHERE id=? AND (? IS NULL OR (status='running' AND lease_token=? AND lease_until>?))",
            (rid, now, int(entered), auto_task_id, lease_token, lease_token, now),
        )
        if cursor.rowcount != 1:
            return None
        return {
            "id": rid,
            "auto_task_id": auto_task_id,
            "status": "running",
            "output": "",
            "started_at": now,
            "finished_at": None,
            "error": None,
        }

    async def enter_run(
        self, task: dict, run_id: str, lease_token: str,
        session_id: str, identity_id: str,
    ) -> bool:
        """Fence the latest plan and publish its session at the same commit."""
        async with message_write_slot(), task_transaction() as db:
            cursor = await db.execute(
                "UPDATE auto_task_runs SET entered=1 WHERE id=? AND lease_token=? AND entered=0 "
                "AND status='running' AND EXISTS (SELECT 1 FROM auto_tasks "
                "WHERE id=? AND lease_token=? AND status='running' AND instruction=? AND working_dir=? "
                "AND enabled=? AND next_run_at IS ? AND trigger_type=? AND trigger_config=?)",
                (run_id, lease_token, task["id"], lease_token, task["instruction"], task["working_dir"],
                 task["enabled"], task["next_run_at"], task["trigger_type"], task["trigger_config"]),
            )
            if cursor.rowcount != 1:
                return False
            now = datetime.now(timezone.utc).isoformat()
            await db.execute(
                "INSERT INTO sessions (id, agent_id, identity_id, title, created_at) VALUES (?,?,?,?,?)",
                (session_id, task["agent_id"], identity_id, f"[自动] {task['title']}", now),
            )
            await db.execute(
                "INSERT INTO messages (id, session_id, role, content, created_at) VALUES (?,?,'user',?,?)",
                (uuid.uuid4().hex[:12], session_id, task["instruction"], now),
            )
            return True

    async def release_unstarted(
        self, task_id: str, lease_token: str, *, cancelled_before_dispatch: str | None = None,
    ) -> None:
        """Only the owner which has not invoked the engine may undo its entry."""
        async with task_transaction() as db:
            if cancelled_before_dispatch is not None:
                # Cancellation can land after the transaction commits but before
                # enter_run returns. Undo only this reservation and untouched draft.
                changed = await db.execute(
                    "UPDATE auto_task_runs SET entered=0 WHERE auto_task_id=? AND lease_token=? "
                    "AND status='running' AND entered=1 AND EXISTS (SELECT 1 FROM auto_tasks "
                    "WHERE id=? AND status='running' AND lease_token=?)",
                    (task_id, lease_token, task_id, lease_token),
                )
                if changed.rowcount:
                    await db.execute(
                        "DELETE FROM sessions WHERE id=? AND "
                        "(SELECT count(*) FROM messages WHERE session_id=?)=1 AND "
                        "EXISTS (SELECT 1 FROM messages WHERE session_id=? AND role='user')",
                        (cancelled_before_dispatch,) * 3,
                    )
            await db.execute(
                "UPDATE auto_tasks SET status='idle', lease_token=NULL, lease_until=NULL "
                "WHERE id=? AND status='running' AND lease_token=? AND EXISTS ("
                "SELECT 1 FROM auto_task_runs WHERE auto_task_id=? AND lease_token=? "
                "AND entered=0 AND status='running')",
                (task_id, lease_token, task_id, lease_token),
            )

    async def pending_deliveries(self) -> list[str]:
        db = await get_app_db()
        rows = await db.execute_fetchall(
            "SELECT id FROM auto_task_runs WHERE delivery_session_id IS NOT NULL ORDER BY finished_at, id"
        )
        return [r["id"] for r in rows]

    async def finish_run(
        self,
        run_id: str,
        status: str,
        output: str,
        error: str | None = None,
        *,
        auto_task_id: str | None = None,
        lease_token: str | None = None,
        force: bool = False,
        delivery_session_id: str | None = None,
    ) -> dict | None:
        """Record a run outcome only while the caller still owns the task lease.

        Without the gate, a worker whose 15-minute lease expired mid-run (and so
        lost the task to a reclaim) could still write a stale run row while a
        second worker executes the same instruction.  ``force=True`` bypasses the
        lease gate for this worker's OWN run row (cancellation or completed-with-
        lost-lease), where the row must be finalized to avoid a phantom 'running'
        row.  Even a force write never downgrades a row that is no longer
        'running' (e.g. a completed run hit by a late cancellation).
        """
        now = datetime.now(timezone.utc).isoformat()
        statement = (
            "UPDATE auto_task_runs SET status=?, output=?, finished_at=?, error=?, "
            "delivery_session_id=(SELECT id FROM sessions WHERE id=?) "
            "WHERE id=? AND status='running'"
        )
        params = (status, output, now, error, delivery_session_id, run_id)
        if auto_task_id is not None and not force:
            statement += (
                " AND auto_task_id=? AND EXISTS (SELECT 1 FROM auto_tasks "
                "WHERE id=? AND status='running' AND lease_token=?)"
            )
            params += (auto_task_id, auto_task_id, lease_token)
        async with task_transaction() as db:
            cursor = await db.execute(statement, params)
            if not cursor.rowcount and not force:
                return None
            rows = await db.execute_fetchall(
                "SELECT * FROM auto_task_runs WHERE id=?", (run_id,)
            )
            if not rows:
                return None
            r = rows[0]
            return {
                "id": r["id"],
                "auto_task_id": r["auto_task_id"],
                "status": r["status"],
                "output": r["output"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "error": r["error"],
                "delivery_pending": r["delivery_session_id"] is not None,
            }

    async def list_runs(self, auto_task_id: str) -> list[dict]:
        db = await get_app_db()
        rows = await db.execute_fetchall(
            "SELECT * FROM auto_task_runs WHERE auto_task_id=? ORDER BY started_at DESC",
            (auto_task_id,),
        )
        return [
            {
                "id": r["id"],
                "auto_task_id": r["auto_task_id"],
                "status": r["status"],
                "output": r["output"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "error": r["error"],
                "delivery_pending": r["delivery_session_id"] is not None,
            }
            for r in rows
        ]

    # ── helpers ──

    @staticmethod
    def _row_to_dict(row) -> dict:
        return {
            "id": row["id"],
            "agent_id": row["agent_id"],
            "title": row["title"],
            "description": row["description"],
            "trigger_type": row["trigger_type"],
            "trigger_config": row["trigger_config"],
            "instruction": row["instruction"],
            "working_dir": row["working_dir"],
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "last_run_at": row["last_run_at"],
            "next_run_at": row["next_run_at"],
            "run_count": row["run_count"],
            "retry_count": row["retry_count"],
            "max_retries": row["max_retries"],
            "lease_until": row["lease_until"],
            "lease_token": row["lease_token"],
            "created_at": row["created_at"],
        }
