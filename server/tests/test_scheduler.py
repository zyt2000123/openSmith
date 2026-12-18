from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import scheduler as scheduler_module  # noqa: E402


@pytest.mark.asyncio
async def test_scheduler_runs_memory_maintenance_after_auto_task_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeAutoTaskService:
        async def tick(self) -> int:
            calls.append("tasks")
            return 0

    async def fake_memory_tick() -> bool:
        calls.append("memory")
        return True

    monkeypatch.setattr(scheduler_module, "_build_service", lambda: FakeAutoTaskService())
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", fake_memory_tick)

    await scheduler_module.run_scheduler_tick()

    assert calls == ["tasks", "memory"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "exited", "cancelled"])
async def test_scheduler_termination_is_reported_while_http_remains_available(monkeypatch, outcome):
    import asyncio
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from app import main

    ended = asyncio.Event()

    async def scheduler(_progress):
        ended.set()
        if outcome == "failed":
            raise RuntimeError("private-scheduler-exception")
        if outcome == "cancelled":
            raise asyncio.CancelledError

    monkeypatch.setattr(main, "run_scheduler", scheduler)
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    expected = pytest.raises(RuntimeError, match="private-scheduler-exception") if outcome == "failed" else nullcontext()
    with expected:
        async with main.lifespan(main.app):
            await asyncio.wait_for(ended.wait(), 2)
            report = await main.health()
            assert "private-scheduler-exception" not in str(report)
    assert report["status"] == "degraded", "a stopped scheduler was reported healthy"
    assert report["scheduler"] == outcome
    assert (await main.health())["status"] == "ok"  # no stale task retained after shutdown


@pytest.mark.asyncio
async def test_single_tick_failure_and_orderly_shutdown_are_not_scheduler_death(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app import main

    first = asyncio.Event()
    closing = []

    async def fail_one_tick(*, include_memory):
        assert not include_memory
        first.set()
        raise RuntimeError("retryable test failure")

    async def close():
        closing.append((await main.health())["status"])

    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    monkeypatch.setattr(main, "close_db", close)
    monkeypatch.setattr(scheduler_module, "run_scheduler_tick", fail_one_tick)
    async with main.lifespan(main.app):
        await asyncio.wait_for(first.wait(), 2)
        report = await main.health()
        assert report["status"] == "ok"
        assert report["scheduler"] == "running"
    assert closing == ["stopping"]


@pytest.mark.asyncio
async def test_slow_memory_does_not_block_or_duplicate_dispatch(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    started, second_poll, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def poll():
        nonlocal calls
        calls += 1
        if calls >= 2 and started.is_set():
            second_poll.set()
        return 0

    async def slow_memory(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    maintenance = AsyncMock(side_effect=slow_memory)
    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=poll))
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", maintenance)
    monkeypatch.setattr(scheduler_module, "TICK_INTERVAL", 0.01)
    scheduler = asyncio.create_task(scheduler_module.run_scheduler())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(second_poll.wait(), 1)
        assert maintenance.await_count == 1
    finally:
        scheduler.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(scheduler, 2)
    assert drained.is_set()


@pytest.mark.asyncio
async def test_overdue_dispatch_recovers_without_restarting(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app import main

    now = 0.0
    entered, resume, recovered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def poll():
        entered.set()
        await resume.wait()
        recovered.set()
        return 0

    monkeypatch.setattr(scheduler_module, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=poll))
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    async with main.lifespan(main.app):
        await asyncio.wait_for(entered.wait(), 2)
        now = 179
        assert (await main.health())["status"] == "ok"
        now = 181
        report = await main.health()
        assert report["scheduler"] == "dispatch_overdue" and report["status"] == "degraded"
        assert (await main.health())["scheduler"] == "dispatch_overdue"  # a probe isn't progress
        resume.set()
        await asyncio.wait_for(recovered.wait(), 2)
        assert (await main.health())["status"] == "ok"


@pytest.mark.asyncio
async def test_repeated_poll_failures_recover_on_a_successful_empty_poll(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app import main

    attempts = 0
    fourth, resume, succeeded = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def poll():
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise RuntimeError("private-retry-detail")
        fourth.set()
        await resume.wait()
        succeeded.set()
        return 0

    monkeypatch.setattr(scheduler_module, "TICK_INTERVAL", 0.01)
    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=poll))
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", AsyncMock(return_value=True))
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    async with main.lifespan(main.app):
        await asyncio.wait_for(fourth.wait(), 2)
        report = await main.health()
        assert report["scheduler"] == "retrying" and report["status"] == "degraded"
        assert "private-retry-detail" not in str(report)
        resume.set()
        await asyncio.wait_for(succeeded.wait(), 2)
        assert (await main.health())["status"] == "ok"


@pytest.mark.asyncio
async def test_memory_progress_is_per_project_and_does_not_hide_stalled_polling(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app import main

    now = 0.0
    projects = [Path("private-a"), Path("private-b")]
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    polled, closed = asyncio.Event(), asyncio.Event()

    async def poll():
        polled.set()
        return 0

    async def maintain(path, services):
        index = projects.index(path)
        entered[index].set()
        await release[index].wait()
        return True

    async def close():
        closed.set()

    async def advance(seconds):
        nonlocal now
        now += seconds
        polled.clear()
        await asyncio.wait_for(polled.wait(), 2)
        return await main.health()

    monkeypatch.setattr(scheduler_module, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(scheduler_module, "TICK_INTERVAL", 0.01)
    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=poll))
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _: projects)
    monkeypatch.setattr(scheduler_module.MemoryMaintenanceService, "idle_tick_state", lambda _: "ready")
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=close))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", maintain)
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    async with main.lifespan(main.app):
        await asyncio.wait_for(entered[0].wait(), 2)
        assert (await advance(1700))["status"] == "ok"
        release[0].set()
        await asyncio.wait_for(entered[1].wait(), 2)
        assert (await advance(1700))["status"] == "ok"
        report = await advance(600)
        assert report["scheduler"] == "memory_overdue" and report["status"] == "degraded"
        assert "private-" not in str(report)
        release[1].set()
        await asyncio.wait_for(closed.wait(), 2)
        assert (await main.health())["status"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("already_closing", [False, True], ids=["during-work", "during-close"])
async def test_shutdown_joins_memory_cleanup(monkeypatch, already_closing):
    """Stopping the scheduler must not interrupt a close already in flight."""
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app import main
    from common import config

    working, closing, release, shutdown = (asyncio.Event() for _ in range(4))
    order = []

    async def maintain(path, services):
        working.set()
        if not already_closing:
            await asyncio.Future()
        return True

    async def close_memory():
        closing.set()
        await release.wait()
        order.append("maintenance")

    async def close_db():
        order.append("database")

    async def serve():
        async with main.lifespan(main.app):
            await shutdown.wait()

    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=AsyncMock(return_value=0)))
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _: [Path("synthetic")])
    monkeypatch.setattr(scheduler_module.MemoryMaintenanceService, "idle_tick_state", lambda _: "ready")
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=close_memory))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", maintain)
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    monkeypatch.setattr(main, "close_db", close_db)
    server = asyncio.create_task(serve())
    try:
        await asyncio.wait_for((closing if already_closing else working).wait(), 2)
        shutdown.set()
        await asyncio.wait_for(closing.wait(), 2)
        done, _ = await asyncio.wait({server}, timeout=0.1)
        assert not done, "runtime exited before memory services closed"
        with pytest.raises(RuntimeError, match="already owns"):
            with main.claim_directory(config.PATHS.data_dir):
                pass
    finally:
        shutdown.set()
        release.set()
        await asyncio.wait_for(server, 3)
    assert order == ["maintenance", "database"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "stalled"])
async def test_memory_keeps_its_cadence_when_dispatch_cannot_finish(monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    polled, maintained_twice, stopped = (asyncio.Event() for _ in range(3))
    attempts = 0

    async def poll():
        polled.set()
        if failure == "exception":
            raise RuntimeError("test dispatch unavailable")
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    async def maintain(progress):
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            maintained_twice.set()
        return True

    dispatch = AsyncMock(side_effect=poll)
    monkeypatch.setattr(scheduler_module, "_build_service", lambda: Mock(tick=dispatch))
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", maintain)
    monkeypatch.setattr(scheduler_module, "TICK_INTERVAL", 0.01)
    task = asyncio.create_task(scheduler_module.run_scheduler())
    try:
        await asyncio.wait_for(polled.wait(), 2)
        await asyncio.wait_for(maintained_twice.wait(), 2)
        assert not task.done()
        if failure == "stalled":
            assert dispatch.await_count == 1, "a second poll overlapped the stuck poll"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    if failure == "stalled":
        assert stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "incomplete"])
async def test_memory_retries_are_independent_and_recover(monkeypatch, failure):
    from unittest.mock import AsyncMock

    progress = scheduler_module.SchedulerProgress()
    maintain = AsyncMock(return_value=False)
    if failure == "exception":
        maintain.side_effect = RuntimeError("private test exception")
    monkeypatch.setattr(scheduler_module, "run_memory_maintenance_tick", maintain)
    for expected in ("running", "running", "memory_retrying"):
        await scheduler_module._maintain(progress)
        assert progress.state() == expected
        assert progress.failures == 0
    progress.failures = 3
    assert progress.state() == "retrying"
    progress.failures = 0
    assert progress.state() == "memory_retrying"
    maintain.side_effect = None
    maintain.return_value = True
    await scheduler_module._maintain(progress)
    assert progress.state() == "running"


def _complete_compilation(path, _services):
    scheduler_module.MemoryMaintenanceService._mark_completed("compile", path)
    return True


@pytest.mark.asyncio
async def test_cooling_memory_does_not_retry_or_inflate_failure_count(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, Mock
    from engine.memory import store

    memory = tmp_path / "memory"
    memory.mkdir()
    scheduler_module.MemoryMaintenanceService.request_compilation(memory)
    store._record_retry_attempt(memory, "compile")
    tick = AsyncMock(return_value=False)
    build = Mock(return_value=Mock(close=AsyncMock()))
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _: [memory])
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", build)
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    progress = scheduler_module.SchedulerProgress()
    for _ in range(4):
        await scheduler_module._maintain(progress)
    assert progress.state() == "running"
    build.assert_not_called()
    tick.assert_not_awaited()
    store._clear_retry_attempt(memory, "compile")
    await scheduler_module._maintain(progress)
    tick.assert_awaited_once()
    assert progress.state() == "running"
    for _ in range(2):
        await scheduler_module._maintain(progress)
    assert progress.state() == "memory_retrying"
    store._record_retry_attempt(memory, "compile")
    await scheduler_module._maintain(progress)
    assert progress.state() == "memory_retrying"
    assert tick.await_count == 3
    store._clear_retry_attempt(memory, "compile")
    tick.side_effect = _complete_compilation
    await scheduler_module._maintain(progress)
    assert progress.state() == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_project", [True, False])
async def test_partial_success_does_not_mask_cooling_work(monkeypatch, tmp_path, same_project):
    from unittest.mock import AsyncMock, Mock
    from engine.memory import store

    service = scheduler_module.MemoryMaintenanceService
    cooling = tmp_path / "a"
    ready = cooling if same_project else tmp_path / "b"
    service.request_compilation(cooling)
    store._record_retry_attempt(cooling, "compile")
    service._mark_pending("dream", ready)
    projects = [cooling] if same_project else [cooling, ready]
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _: projects)
    monkeypatch.setattr(
        scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock())
    )
    tick = AsyncMock(return_value=True)
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    progress = scheduler_module.SchedulerProgress(memory_failures=3)
    await scheduler_module._maintain(progress)
    tick.assert_awaited_once()
    assert tick.await_args.args[0] == ready
    assert progress.state() == "memory_retrying"
    assert progress.memory_failures == 3
    service._mark_completed("dream", ready)
    store._clear_retry_attempt(cooling, "compile")
    tick.side_effect = _complete_compilation
    await scheduler_module._maintain(progress)
    assert tick.await_args.args[0] == cooling
    assert progress.state() == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", ["cooldown", "backlog"])
async def test_recheck_unfinished_work_after_successful_batch(monkeypatch, tmp_path, remaining):
    from unittest.mock import AsyncMock, Mock
    from engine.memory import store

    service = scheduler_module.MemoryMaintenanceService
    first, second = tmp_path / "a", tmp_path / "b"
    for path in (first, second):
        service.request_compilation(path)
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _: [first, second])
    monkeypatch.setattr(
        scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock())
    )

    async def maintain(path, _):
        if path == first:
            service._mark_completed("compile", first)
            if remaining == "cooldown":
                store._record_retry_attempt(second, "compile")
        # The other project started cooling after discovery, or completed
        # a bounded batch and still has unread evidence.
        return True

    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", maintain)
    progress = scheduler_module.SchedulerProgress(memory_failures=3)
    await scheduler_module._maintain(progress)
    assert progress.state() == "memory_retrying"
    assert progress.memory_failures == 3
    service._mark_completed("compile", second)
    await scheduler_module._maintain(progress)
    assert progress.state() == "running"
