from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import importlib

import aiosqlite
import pytest
import pytest_asyncio

from app.infrastructure import schema as schema_module
from app.infrastructure.repositories.auto_task_repo import AutoTaskRepo


@pytest.fixture(autouse=True)
def memory_transactions(monkeypatch):
    # These unit fixtures use :memory: databases. File-based transaction
    # boundaries are exercised independently in test_auto_task_recovery.py.
    from app.infrastructure.repositories import auto_task_repo

    @asynccontextmanager
    async def transaction():
        db = await auto_task_repo.get_app_db()
        try:
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    monkeypatch.setattr(auto_task_repo, "task_transaction", transaction)


@pytest_asyncio.fixture
async def recovery_db(monkeypatch):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await schema_module.ensure_schema(db)

        async def get_db():
            return db

        monkeypatch.setattr("app.infrastructure.repositories.auto_task_repo.get_app_db", get_db)
        yield db


async def _interrupted_run(repo, *, trigger="interval", enabled=True):
    now = datetime.now(timezone.utc)
    task = await repo.create("smith", {
        "title": "report", "instruction": "prepare", "working_dir": "/tmp/project",
        "trigger_type": trigger, "trigger_config": {"manual": "", "interval": "3600", "cron": "0 * * * *"}[trigger],
        "enabled": enabled,
        "next_run_at": None if trigger == "manual" else (now - timedelta(hours=1)).isoformat(),
    })
    token = await repo.claim_running(task["id"])
    run = await repo.create_run(task["id"])
    return task["id"], token, run["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("trigger", "enabled"), [("manual", True), ("interval", False), ("cron", True)])
async def test_poll_recovers_leases_that_were_live_at_startup(recovery_db, trigger, enabled):
    repo = AutoTaskRepo()
    task_id, token, run_id = await _interrupted_run(repo, trigger=trigger, enabled=enabled)
    await schema_module.ensure_schema(recovery_db)  # Relaunch before the lease expires.
    assert await repo.list_due_tasks() == []
    assert (await repo.get(task_id))["lease_token"] == token
    assert (await repo.list_runs(task_id))[0]["status"] == "running"

    await repo.update(task_id, {"lease_until": "2000-01-01T00:00:00+00:00"})
    before = datetime.now(timezone.utc)
    assert await repo.list_due_tasks() == [], "the interrupted slot must not replay"
    current = await repo.get(task_id)
    assert current["status"] == "idle"
    assert current["lease_token"] is None and current["lease_until"] is None
    assert current["enabled"] is enabled
    if trigger == "manual":
        assert current["next_run_at"] is None
    else:
        assert datetime.fromisoformat(current["next_run_at"]) > before
    (run,) = await repo.list_runs(task_id)
    assert run["id"] == run_id and run["status"] == "failed"
    assert run["finished_at"] and "interrupt" in run["error"]
    assert await repo.list_due_tasks() == []
    assert await repo.get(task_id) == current


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [True, False])
async def test_recovery_does_not_replay_an_already_completed_run(recovery_db, startup):
    repo = AutoTaskRepo()
    task_id, token, run_id = await _interrupted_run(repo)
    # Power loss after output was saved, before finish_task advanced the schedule.
    await repo.finish_run(run_id, "completed", "saved", auto_task_id=task_id, lease_token=token)
    await repo.update(task_id, {"lease_until": None})
    if startup:
        await schema_module.ensure_schema(recovery_db)
    assert await repo.list_due_tasks() == []
    (run,) = await repo.list_runs(task_id)
    assert (run["status"], run["output"]) == ("completed", "saved")
    task = await repo.get(task_id)
    assert task["status"] == "idle"
    assert datetime.fromisoformat(task["next_run_at"]) > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_explicit_reclaim_closes_only_the_previous_run(recovery_db):
    repo = AutoTaskRepo()
    task_id, old, old_run = await _interrupted_run(repo)
    await repo.update(task_id, {"lease_until": None})
    new = await repo.claim_running(task_id)
    assert new and new != old
    assert await repo.create_run(task_id, lease_token=old) is None
    new_run = await repo.create_run(task_id, lease_token=new)
    assert await repo.list_due_tasks() == []
    runs = {row["id"]: row["status"] for row in await repo.list_runs(task_id)}
    assert runs == {old_run: "failed", new_run["id"]: "running"}
    assert (await repo.get(task_id))["lease_token"] == new


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["renew", "reclaim", "reschedule"])
async def test_new_owner_renewal_or_schedule_edit_beats_stale_recovery(recovery_db, monkeypatch, change):
    repo = AutoTaskRepo()
    task_id, token, old_run = await _interrupted_run(repo)
    await repo.update(task_id, {"lease_until": None})
    read = recovery_db.execute_fetchall
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    async def read_then_change(*args, **kwargs):
        rows = await read(*args, **kwargs)
        if args[0].startswith("SELECT 1 FROM auto_tasks"):
            return rows  # Only interleave after reading the actual lease snapshot.
        monkeypatch.setattr(recovery_db, "execute_fetchall", read)
        if change == "renew":
            assert await repo.renew_lease(task_id, token)
        elif change == "reclaim":
            new = await repo.claim_running(task_id)
            assert new and await repo.create_run(task_id, lease_token=new)
        else:
            await repo.update(task_id, {"next_run_at": future})
        return rows

    monkeypatch.setattr(recovery_db, "execute_fetchall", read_then_change)
    assert await repo.list_due_tasks() == []
    current = await repo.get(task_id)
    runs = {row["id"]: row["status"] for row in await repo.list_runs(task_id)}
    assert current["status"] == "running"
    if change == "reclaim":
        assert current["lease_token"] != token
        assert runs[old_run] == "failed" and list(runs.values()).count("running") == 1
    else:
        assert current["lease_token"] == token
        assert runs == {old_run: "running"}
    if change == "reschedule":
        assert await repo.list_due_tasks() == []
        current = await repo.get(task_id)
        assert current["status"] == "idle" and current["next_run_at"] == future


@pytest.mark.asyncio
async def test_poll_snapshot_cannot_reclaim_a_recovered_slot(recovery_db):
    repo = AutoTaskRepo()
    task_id, _, _ = await _interrupted_run(repo)
    previous = (await repo.get(task_id))["next_run_at"]
    await repo.update(task_id, {"lease_until": None})
    assert await repo.claim_running(task_id, due_at=previous) is None
    assert await repo.list_due_tasks() == []
    assert await repo.claim_running(task_id, due_at=previous) is None


@pytest.mark.asyncio
async def test_crash_before_creating_any_run_keeps_the_unstarted_slot_due(recovery_db):
    repo = AutoTaskRepo()
    task = await repo.create("smith", {
        "title": "report", "instruction": "prepare", "working_dir": "/tmp/project",
        "trigger_type": "interval", "trigger_config": "3600",
        "next_run_at": "2000-01-01T00:00:00+00:00",
    })
    token = await repo.claim_running(task["id"], due_at=task["next_run_at"])
    await repo.update(task["id"], {"lease_until": None})
    assert await repo.create_run(task["id"], lease_token=token) is None
    (pending,) = await repo.list_due_tasks()
    assert pending["next_run_at"] == task["next_run_at"]
    assert await repo.claim_running(task["id"], due_at=task["next_run_at"])


@pytest.mark.asyncio
async def test_expiry_and_interrupted_run_are_one_atomic_write(recovery_db):
    repo = AutoTaskRepo()
    task_id, token, _ = await _interrupted_run(repo)
    await repo.update(task_id, {"lease_until": None})
    await recovery_db.execute(
        "CREATE TRIGGER refuse_recovery BEFORE UPDATE ON auto_task_runs "
        "BEGIN SELECT RAISE(ABORT, 'cannot save history'); END"
    )
    with pytest.raises(aiosqlite.IntegrityError, match="cannot save history"):
        await repo.list_due_tasks()
    await recovery_db.commit()  # A concurrent writer on the shared connection.
    assert (await repo.get(task_id))["lease_token"] == token
    assert (await repo.list_runs(task_id))[0]["status"] == "running"


@pytest.mark.asyncio
async def test_auto_task_schema_migrates_retry_lease_and_working_directory_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE auto_tasks (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            trigger_type TEXT NOT NULL DEFAULT 'manual',
            trigger_config TEXT NOT NULL DEFAULT '',
            instruction TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'idle',
            last_run_at TEXT,
            next_run_at TEXT,
            run_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )

    await schema_module.ensure_schema(db)
    async with db.execute("PRAGMA table_info(auto_tasks)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}

    assert {
        "working_dir",
        "retry_count",
        "max_retries",
        "lease_until",
        "lease_token",
    } <= columns
    await db.close()


@pytest.mark.asyncio
async def test_auto_task_claim_uses_a_lease_to_prevent_duplicate_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()
    await repo.create(
        "smith",
        {
            "title": "probe",
            "instruction": "check",
            "working_dir": "/tmp/project",
            "trigger_type": "interval",
            "trigger_config": "60",
            "next_run_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    task = (await repo.list_by_agent("smith"))[0]

    lease_token = await repo.claim_running(task["id"])
    assert lease_token is not None
    assert await repo.claim_running(task["id"]) is None
    claimed = await repo.get(task["id"])
    assert claimed is not None
    assert claimed["lease_until"] is not None
    assert claimed["lease_token"] == lease_token
    assert await repo.renew_lease(task["id"], lease_token) is True
    assert await repo.finish_task(task["id"], "idle", None, lease_token, retry_count=0) is True
    assert await repo.finish_task(task["id"], "idle", None, lease_token, retry_count=99) is False

    await db.close()


@pytest.mark.asyncio
async def test_stale_lease_cannot_overwrite_retry_state_after_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()
    task = await repo.create(
        "smith",
        {
            "title": "probe",
            "instruction": "check",
            "working_dir": "/tmp/project",
            "retry_count": 2,
        },
    )
    first_lease = await repo.claim_running(task["id"])
    assert first_lease is not None
    await db.execute(
        "UPDATE auto_tasks SET lease_until=? WHERE id=?",
        ("2000-01-01T00:00:00+00:00", task["id"]),
    )
    await db.commit()
    second_lease = await repo.claim_running(task["id"])
    assert second_lease is not None and second_lease != first_lease

    assert await repo.finish_task(
        task["id"],
        "idle",
        None,
        first_lease,
        retry_count=99,
    ) is False
    current = await repo.get(task["id"])
    assert current is not None
    assert current["retry_count"] == 2
    assert current["lease_token"] == second_lease

    await db.close()


@pytest.mark.asyncio
async def test_auto_task_working_dir_round_trips_through_all_read_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()
    task = await repo.create(
        "smith",
        {
            "title": "probe",
            "instruction": "check",
            "working_dir": "/tmp/project",
            "trigger_type": "interval",
            "trigger_config": "60",
            "next_run_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    # The scheduler reads tasks via _row_to_dict (get/list_by_agent/list_due_tasks);
    # losing working_dir there made every auto task fail with "no working directory".
    assert task["working_dir"] == "/tmp/project"
    assert (await repo.get(task["id"]))["working_dir"] == "/tmp/project"
    assert (await repo.list_by_agent("smith"))[0]["working_dir"] == "/tmp/project"
    assert (await repo.list_due_tasks())[0]["working_dir"] == "/tmp/project"

    await repo.update(task["id"], {"working_dir": "/tmp/other"})
    assert (await repo.get(task["id"]))["working_dir"] == "/tmp/other"

    await db.close()


@pytest.mark.asyncio
async def test_schema_migrates_legacy_space_timestamps_to_iso_format() -> None:
    """Rows written by the old datetime('now') default (space separator) must be
    normalized to the T-separated format on startup so TEXT ordering stays sane."""
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    await db.execute(
        "INSERT INTO sessions (id, agent_id, created_at) VALUES (?, ?, ?)",
        ("legacy", "smith", "2026-07-20 12:00:00"),
    )
    await db.execute(
        "INSERT INTO sessions (id, agent_id, created_at) VALUES (?, ?, ?)",
        ("modern", "smith", "2026-07-20T12:00:00+00:00"),
    )
    await db.commit()

    await schema_module.ensure_schema(db)

    rows = await db.execute_fetchall("SELECT id, created_at FROM sessions ORDER BY id")
    assert dict(rows[0]) == {"id": "legacy", "created_at": "2026-07-20T12:00:00"}
    assert dict(rows[1]) == {"id": "modern", "created_at": "2026-07-20T12:00:00+00:00"}

    # Idempotent: a second pass must not touch the already-normalized rows.
    await schema_module.ensure_schema(db)
    rows = await db.execute_fetchall("SELECT id, created_at FROM sessions ORDER BY id")
    assert dict(rows[0])["created_at"] == "2026-07-20T12:00:00"

    await db.close()


@pytest.mark.asyncio
async def test_startup_reset_only_reclaims_expired_leases() -> None:
    """ensure_schema must not steal a *live* lease from a running worker.

    The shared DB can be opened by several processes (server workers, CLI,
    dev-reloads); resetting a live lease lets a second process reclaim a task
    that is still executing, running the same instruction twice.
    """
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    await db.execute(
        "INSERT INTO auto_tasks (id, agent_id, title, description, trigger_type, "
        "trigger_config, instruction, enabled, status, next_run_at, created_at, "
        "working_dir, lease_until, lease_token) VALUES "
        "('live', 'a', 't', '', 'manual', '', 'x', 1, 'running', NULL, ?, ?, ?, ?), "
        "('expired', 'a', 't', '', 'manual', '', 'x', 1, 'running', NULL, ?, ?, ?, ?)",
        (now, "wd", future, "live-token", now, "wd", past, "old-token"),
    )
    await db.commit()

    # A second process booting now must leave the live lease untouched.
    await schema_module.ensure_schema(db)

    async with db.execute("SELECT id, status, lease_token FROM auto_tasks ORDER BY id") as cursor:
        rows = {row["id"]: row for row in await cursor.fetchall()}
    assert rows["live"]["status"] == "running"
    assert rows["live"]["lease_token"] == "live-token"
    assert rows["expired"]["status"] == "idle"
    assert rows["expired"]["lease_token"] is None
    await db.close()


@pytest.mark.asyncio
async def test_finish_run_is_gated_on_the_owning_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker that lost its lease must not record a stale run row."""
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()

    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO auto_tasks (id, agent_id, title, description, trigger_type, "
        "trigger_config, instruction, enabled, status, next_run_at, created_at, "
        "working_dir, lease_until, lease_token) VALUES "
        "('task-1', 'a', 't', '', 'manual', '', 'x', 1, 'running', NULL, ?, ?, ?, ?)",
        (now, "wd", now, "current-token"),
    )
    run = await repo.create_run("task-1")
    await db.commit()

    # The current owner records its run fine...
    finished = await repo.finish_run(
        run["id"], "completed", "ok", auto_task_id="task-1", lease_token="current-token"
    )
    assert finished is not None
    # ...but a superseded worker (wrong token) cannot overwrite it.
    await db.execute(
        "UPDATE auto_tasks SET status='running', lease_token='new-token', lease_until=? "
        "WHERE id='task-1'",
        (now,),
    )
    await db.commit()
    stale = await repo.finish_run(
        run["id"], "completed", "stale", auto_task_id="task-1", lease_token="old-token"
    )
    assert stale is None
    await db.close()


@pytest.mark.asyncio
async def test_lease_claim_is_atomic_under_concurrent_contention(monkeypatch) -> None:
    """Ten concurrent workers claiming one task must yield exactly one winner.

    claim_running's atomic UPDATE ... WHERE lease guard is the fencing primitive:
    under real concurrency, a second worker must never observe the task as
    claimable while the first still holds a live lease.
    """
    import asyncio
    import importlib

    import aiosqlite

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()
    await repo.create(
        "smith",
        {
            "title": "probe",
            "instruction": "check",
            "working_dir": "/tmp/project",
            "trigger_type": "interval",
            "trigger_config": "60",
            "next_run_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    task = (await repo.list_by_agent("smith"))[0]

    tokens = await asyncio.gather(*[repo.claim_running(task["id"]) for _ in range(10)])
    winners = [token for token in tokens if token is not None]
    assert len(winners) == 1

    # The superseded workers cannot renew or finish the lease they never won.
    assert await repo.renew_lease(task["id"], "not-the-winner") is False
    assert await repo.finish_task(task["id"], "idle", None, "not-the-winner") is False
    # A second claim while the winner holds a live lease still fails.
    assert await repo.claim_running(task["id"]) is None

    # After the winner releases, the task is claimable again.
    assert await repo.finish_task(task["id"], "idle", None, winners[0]) is True
    assert await repo.claim_running(task["id"]) is not None
    await db.close()


@pytest.mark.asyncio
async def test_lease_expiry_reclaim_is_fenced_by_token(monkeypatch) -> None:
    """A lease that expired is re-claimable, but the superseded worker's token
    can never release the new holder's lease (fencing by token, not by time)."""
    import importlib

    import aiosqlite

    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await schema_module.ensure_schema(db)
    repo_module = importlib.import_module("app.infrastructure.repositories.auto_task_repo")

    async def fake_get_app_db():
        return db

    monkeypatch.setitem(repo_module.AutoTaskRepo.create.__globals__, "get_app_db", fake_get_app_db)
    repo = AutoTaskRepo()
    await repo.create(
        "smith",
        {
            "title": "probe",
            "instruction": "check",
            "working_dir": "/tmp/project",
            "trigger_type": "interval",
            "trigger_config": "60",
            "next_run_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    task = (await repo.list_by_agent("smith"))[0]

    old_worker = await repo.claim_running(task["id"])
    assert old_worker is not None

    # Simulate the 15-minute lease lapsing (worker A stalls past expiry).
    past = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
    await db.execute(
        "UPDATE auto_tasks SET lease_until=? WHERE id=?",
        (past, task["id"]),
    )
    await db.commit()

    # Worker B reclaims the expired lease.
    new_worker = await repo.claim_running(task["id"])
    assert new_worker is not None
    assert new_worker != old_worker

    # A (superseded) cannot renew or release B's lease; only B's token works.
    assert await repo.renew_lease(task["id"], old_worker) is False
    assert await repo.finish_task(task["id"], "idle", None, old_worker) is False
    assert await repo.renew_lease(task["id"], new_worker) is True
    assert await repo.finish_task(task["id"], "idle", None, new_worker) is True
    await db.close()
