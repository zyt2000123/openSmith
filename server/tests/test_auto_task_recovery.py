"""Offline adversarial checks. Use the real WAL file and a controllable UTC clock."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from common import config
from common.database import close_db
from app.infrastructure import schema
from app.infrastructure.database import get_app_db
from app.infrastructure.repositories import auto_task_repo
from app.infrastructure.repositories.agent_profile_repo import AgentProfileRepo
from app.infrastructure.repositories.session_repo import SessionRepo
from app.schemas.auto_task import AutoTaskUpdate
from app.services import auto_task_service as tasks, scheduler
from app.utils import cron

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def work(tmp_path, monkeypatch):
    class Clock(datetime):
        reading = datetime(2026, 1, 1, 1, 0, 20, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.reading

        @classmethod
        def advance(cls, seconds):
            cls.reading += timedelta(seconds=seconds)

    for module in (tasks, auto_task_repo, schema, cron):
        monkeypatch.setattr(module, "datetime", Clock)

    db = await get_app_db()
    agents = AgentProfileRepo()
    agent_id = (await agents.create({"name": "Smith", "role": "personal-assistant"}))["id"]
    repo = auto_task_repo.AutoTaskRepo()
    service = tasks.AutoTaskService(repo, agents, SessionRepo())
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    release.set()

    async def reply(request, *_):
        calls.append((request.message, request.working_dir))
        entered.set()
        await release.wait()
        return SimpleNamespace(text="saved result", had_tools=True)

    async def create(name="plan", *, every_minute=False):
        return await repo.create(agent_id, {
            "title": name, "instruction": name, "working_dir": str(old),
            "trigger_type": "cron" if every_minute else "interval",
            "trigger_config": "* * * * *" if every_minute else "3600",
            "next_run_at": Clock.now().isoformat(),
        })

    async def drain():
        await asyncio.gather(*list(tasks._BACKGROUND_RUNS))
        await asyncio.sleep(0)
        assert not tasks._BACKGROUND_RUNS and not auto_task_repo.ACTIVE_TASK_IDS

    monkeypatch.setattr(tasks, "load_runtime_identity_catalog", lambda: SimpleNamespace(
        resolve=lambda _: SimpleNamespace(identity_id="smith"),
    ))
    monkeypatch.setattr(tasks, "build_engine_runtime", lambda *a, **kw: (None, None))
    monkeypatch.setattr(tasks, "engine_reply_with_runtime", reply)
    try:
        yield SimpleNamespace(
            db=db, repo=repo, service=service, calls=calls, entered=entered, release=release,
            create=create, drain=drain, clock=Clock, agent_id=agent_id, new=str(new),
        )
    finally:
        release.set()
        await tasks.cancel_background_runs()
        await close_db()


async def test_poll_does_not_execute_stale_instructions_or_working_directory(work):
    task = await work.create()
    (snapshot,) = await work.repo.list_due_tasks()
    await work.service.update_auto_task(
        work.agent_id, task["id"], AutoTaskUpdate(instruction="edited", working_dir=work.new),
    )
    assert await work.service.start_auto_task(snapshot)
    await work.drain()
    assert work.calls == [("edited", work.new)]


async def test_an_edit_during_session_setup_fences_the_old_execution(work, monkeypatch):
    task = await work.create()
    original = work.repo.enter_run

    async def edit(*args):
        await work.repo.update(task["id"], {"instruction": "changed"})
        return await original(*args)

    monkeypatch.setattr(work.repo, "enter_run", edit)
    assert await work.service.tick() == 1
    await work.drain()
    assert not work.calls
    assert not await work.service.session_repo.list_by_agent(work.agent_id)
    (pending,) = await work.repo.list_due_tasks()
    assert pending["instruction"] == "changed" and pending["run_count"] == 0


@pytest.mark.parametrize("failure", ["insert", "ack"])
async def test_successful_engine_result_survives_failed_delivery_and_retries_only_storage(work, failure):
    task = await work.create()
    trigger = ("BEFORE INSERT ON messages WHEN NEW.role='assistant'" if failure == "insert" else
               "BEFORE UPDATE OF delivery_session_id ON auto_task_runs WHEN NEW.delivery_session_id IS NULL")
    await work.db.execute(f"CREATE TRIGGER refuse_delivery {trigger} "
                          "BEGIN SELECT RAISE(ABORT,'cannot save'); END")
    await work.db.commit()
    assert await work.service.tick() == 1
    await work.drain()
    (run,) = await work.service.list_runs(work.agent_id, task["id"])
    assert run.status == "completed" and run.output == "saved result" and run.delivery_pending
    assert (await work.repo.get(task["id"]))["retry_count"] == 0
    assert not await work.db.execute_fetchall("SELECT id FROM messages WHERE role='assistant'")
    await work.db.execute("DROP TRIGGER refuse_delivery")
    await work.db.commit()
    await close_db()
    work.clock.advance(61)
    assert await scheduler._build_service().tick() == 0
    await asyncio.gather(work.service.session_repo.deliver_reply(run.id), work.service.session_repo.deliver_reply(run.id))
    assert len(work.calls) == 1
    assert not await work.repo.pending_deliveries()
    db = await get_app_db()
    rows = await db.execute_fetchall("SELECT content FROM messages WHERE role='assistant'")
    assert [row[0] for row in rows] == ["saved result"]


async def test_oldest_due_tasks_get_slots_despite_minutely_competition(work):
    ids = [(await work.create(str(i), every_minute=True))["id"] for i in range(6)]
    for _ in range(8):
        work.release.clear()
        assert await work.service.tick() == 4
        work.clock.advance(2)
        work.release.set()
        await work.drain()
        work.clock.advance(58)
    counts = [(await work.repo.get(tid))["run_count"] for tid in ids]
    assert min(counts) >= 4 and sum(counts) == 32


async def test_waking_worker_keeps_lease_and_rejects_manual_overlap(work):
    task = await work.create()
    work.release.clear()
    assert await work.service.tick() == 1
    await asyncio.wait_for(work.entered.wait(), 3)
    work.clock.advance(901)
    assert not await work.repo.list_due_tasks()
    assert (await work.repo.get(task["id"]))["status"] == "running"
    with pytest.raises(HTTPException) as exc:
        await scheduler._build_service().trigger_auto_task(work.agent_id, task["id"])
    assert exc.value.status_code == 409
    work.release.set()
    await work.drain()
    (run,) = await work.repo.list_runs(task["id"])
    assert len(work.calls) == 1 and run["status"] == "completed" and run["output"] == "saved result"


@pytest.mark.parametrize("fail", [False, True])
async def test_edit_after_last_read_wins_over_completion_and_retry(work, monkeypatch, fail):
    task = await work.create()
    original = work.repo.finish_task
    edited = False

    async def change_plan(*args, **kwargs):
        nonlocal edited
        if not edited:
            edited = True
            await work.service.update_auto_task(
                work.agent_id, task["id"], AutoTaskUpdate(trigger_config="86400", max_retries=0),
            )
        return await original(*args, **kwargs)

    async def unavailable(*_):
        raise RuntimeError("offline provider unavailable")

    if fail:
        monkeypatch.setattr(tasks, "engine_reply_with_runtime", unavailable)
    monkeypatch.setattr(work.repo, "finish_task", change_plan)
    assert await work.service.tick() == 1
    await work.drain()
    saved = await work.repo.get(task["id"])
    assert edited and saved["run_count"] == 1 and saved["retry_count"] == 0
    assert datetime.fromisoformat(saved["next_run_at"]) == work.clock.now() + timedelta(days=1)
    work.clock.advance(61)
    assert not await work.repo.list_due_tasks()


async def test_failed_run_reservation_does_not_strand_leases_or_report_green(work):
    task = await work.create()
    await work.db.execute("CREATE TRIGGER refuse_run BEFORE INSERT ON auto_task_runs "
                          "BEGIN SELECT RAISE(ABORT, 'busy'); END")
    await work.db.commit()
    progress = scheduler.SchedulerProgress()
    for _ in range(3):
        await scheduler._dispatch(progress)
        assert (await work.repo.get(task["id"]))["status"] == "idle"
    assert progress.state() == "retrying"
    assert not await work.repo.list_runs(task["id"])
    await work.db.execute("DROP TRIGGER refuse_run")
    await work.db.commit()
    await scheduler._dispatch(progress)
    await work.drain()
    assert progress.state() == "running" and len(work.calls) == 1


async def test_abort_during_lease_recovery_does_not_hold_a_sqlite_writer(work):
    task = await work.create()
    token = await work.repo.claim_running(task["id"])
    await work.repo.create_run(task["id"], lease_token=token)
    work.clock.advance(901)
    await work.db.execute("CREATE TRIGGER refuse_recovery BEFORE UPDATE ON auto_task_runs "
                          "BEGIN SELECT RAISE(ABORT, 'failed recovery'); END")
    await work.db.commit()
    for _ in range(2):
        with pytest.raises(sqlite3.IntegrityError, match="failed recovery"):
            await work.repo.list_due_tasks()
        assert not work.db.in_transaction
        with closing(sqlite3.connect(config.PATHS.sqlite_path, timeout=0.025)) as writer:
            writer.execute("BEGIN IMMEDIATE")
        assert (await work.repo.get(task["id"]))["lease_token"] == token


@pytest.mark.parametrize("phase", ["reserved", "entered", "finished"])
async def test_reopen_replays_only_unentered_work_and_accounts_for_completion_once(work, phase):
    task = await work.create()
    current, token, run = await work.repo.claim_for_run(task, due_at=task["next_run_at"])
    if phase != "reserved":
        assert await work.repo.enter_run(current, run["id"], token, "session", "smith")
    if phase == "finished":
        await work.repo.finish_run(run["id"], "completed", "saved",
                                   auto_task_id=task["id"], lease_token=token)
    work.clock.advance(901)
    await close_db()
    for _ in range(2):
        due = await work.repo.list_due_tasks()
        assert bool(due) == (phase == "reserved")
        saved = await work.repo.get(task["id"])
        assert saved["run_count"] == int(phase != "reserved")
        assert bool(saved["last_run_at"]) == (phase != "reserved")
        (history,) = await work.repo.list_runs(task["id"])
        assert history["status"] == ("completed" if phase == "finished" else "failed")


async def test_immediate_shutdown_releases_unstarted_job_without_skipping_slot(work):
    await work.create()
    assert await work.service.tick() == 1
    await tasks.cancel_background_runs()
    assert not work.calls and not auto_task_repo.ACTIVE_TASK_IDS
    (due,) = await work.repo.list_due_tasks()
    assert due["run_count"] == 0


@pytest.mark.parametrize("table,new_status", [("auto_task_runs", "completed"), ("auto_tasks", "idle")])
async def test_failed_finalization_never_holds_a_shared_write_lock(work, table, new_status):
    task = await work.create()
    current, token, run = await work.repo.claim_for_run(task, due_at=task["next_run_at"])
    assert await work.repo.enter_run(current, run["id"], token, "session", "smith")
    await work.db.execute(f"CREATE TRIGGER reject_finish BEFORE UPDATE OF status ON {table} "
                          f"WHEN NEW.status='{new_status}' BEGIN SELECT RAISE(ABORT,'blocked'); END")
    await work.db.commit()
    save = work.service._record_outcome(current, run, token, output="done", session_id="session")
    if table == "auto_task_runs":
        with pytest.raises(sqlite3.IntegrityError, match="blocked"):
            await save
    else:
        assert (await save).status == "completed"
    assert not work.db.in_transaction
    with closing(sqlite3.connect(config.PATHS.sqlite_path, timeout=0.025)) as writer:
        writer.execute("BEGIN IMMEDIATE")
    work.clock.advance(901)
    await work.db.execute("DROP TRIGGER reject_finish")
    await work.db.commit()
    assert not await work.repo.list_due_tasks()
    assert (await work.repo.get(task["id"]))["run_count"] == 1


async def test_cancel_during_entry_commit_releases_slot_and_untouched_draft(work, monkeypatch):
    task = await work.create()
    original = work.repo.enter_run

    async def cancel_after_commit(*args):
        assert await original(*args)
        raise asyncio.CancelledError

    monkeypatch.setattr(work.repo, "enter_run", cancel_after_commit)
    assert await work.service.tick() == 1
    await asyncio.gather(*list(tasks._BACKGROUND_RUNS), return_exceptions=True)
    assert not work.calls
    assert not await work.service.session_repo.list_by_agent(work.agent_id)
    (due,) = await work.repo.list_due_tasks()
    assert due["id"] == task["id"] and due["run_count"] == 0


async def test_delete_during_execution_or_delivery_cannot_discard_the_result(work):
    task = await work.create()
    work.release.clear()
    await work.db.execute("CREATE TRIGGER refuse_reply BEFORE INSERT ON messages WHEN NEW.role='assistant' "
                          "BEGIN SELECT RAISE(ABORT,'failed reply'); END")
    await work.db.commit()
    assert await work.service.tick() == 1
    await asyncio.wait_for(work.entered.wait(), 3)
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            await work.service.delete_auto_task(work.agent_id, task["id"])
        assert exc.value.status_code == 409
        work.release.set()
        await work.drain()
    await work.db.execute("DROP TRIGGER refuse_reply")
    await work.db.commit()
    assert await work.service.tick() == 0
    await work.service.delete_auto_task(work.agent_id, task["id"])
    assert await work.repo.get(task["id"]) is None
    (session,) = await work.service.session_repo.list_by_agent(work.agent_id)
    assert session["last_message_preview"] == "saved result"


@pytest.mark.parametrize("phase", ["running", "queued", "lower_limit"])
async def test_old_failure_never_starts_an_edited_instruction_early(work, monkeypatch, phase):
    task = await work.create()
    calls = []

    async def unavailable(request, *_):
        calls.append(request.message)
        if phase == "running":
            await work.service.update_auto_task(
                work.agent_id, task["id"], AutoTaskUpdate(trigger_type="interval", trigger_config="86400",
                                                         instruction="new action"),
            )
        raise RuntimeError("provider offline")

    monkeypatch.setattr(tasks, "engine_reply_with_runtime", unavailable)
    if phase == "running":
        await work.service.update_auto_task(work.agent_id, task["id"], AutoTaskUpdate(trigger_type="manual"))
        await work.service.trigger_auto_task(work.agent_id, task["id"])
    else:
        assert await work.service.tick() == 1
    await work.drain()
    if phase != "running":
        assert (await work.repo.get(task["id"]))["retry_count"] == 1
        change = AutoTaskUpdate(max_retries=0) if phase == "lower_limit" else AutoTaskUpdate(instruction="new")
        await work.service.update_auto_task(work.agent_id, task["id"], change)
    work.clock.advance(61)
    assert await work.service.tick() == 0
    assert (await work.repo.get(task["id"]))["retry_count"] == 0
    assert calls == ["plan"]


async def test_concurrent_partial_edit_cannot_install_a_mismatched_trigger(work, monkeypatch):
    task = await work.create()
    original = work.repo.update

    async def switch_type(task_id, updates, **kwargs):
        await original(task_id, {"trigger_type": "manual", "trigger_config": "", "next_run_at": None})
        return await original(task_id, updates, **kwargs)

    monkeypatch.setattr(work.repo, "update", switch_type)
    with pytest.raises(HTTPException) as exc:
        await work.service.update_auto_task(
            work.agent_id, task["id"], AutoTaskUpdate(trigger_config="7200"),
        )
    assert exc.value.status_code == 409
    saved = await work.repo.get(task["id"])
    assert saved["trigger_type"] == "manual" and saved["next_run_at"] is None


async def test_legacy_running_rows_are_never_mistaken_for_unentered_reservations(work):
    task = await work.create()
    await work.repo.claim_running(task["id"])
    await work.db.execute("DROP TABLE auto_task_runs")
    await work.db.execute(
        "CREATE TABLE auto_task_runs (id TEXT PRIMARY KEY, auto_task_id TEXT, status TEXT, "
        "output TEXT, started_at TEXT, finished_at TEXT, error TEXT)"
    )
    await work.db.execute(
        "INSERT INTO auto_task_runs VALUES ('prior', ?, 'running', '', ?, NULL, NULL)",
        (task["id"], work.clock.now().isoformat()),
    )
    await work.db.commit()
    work.clock.advance(901)
    await close_db()
    assert not await work.repo.list_due_tasks()
    (run,) = await work.repo.list_runs(task["id"])
    assert run["id"] == "prior" and run["status"] == "failed" and not run["delivery_pending"]
