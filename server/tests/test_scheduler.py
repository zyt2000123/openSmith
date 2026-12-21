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
async def test_memory_progress_is_per_project_and_does_not_hide_stalled_polling(monkeypatch, tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app import main

    now = 0.0
    projects = [tmp_path / "private-a", tmp_path / "private-b"]
    for project in projects:
        project.mkdir()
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
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: projects)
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
async def test_shutdown_joins_memory_cleanup(monkeypatch, already_closing, tmp_path):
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
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: [tmp_path])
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
@pytest.mark.parametrize("change", ["moved", "replaced", "link", "evidence", "marker", "done", "cooldown"])
async def test_recheck_project_before_dispatch(monkeypatch, tmp_path, change):
    from unittest.mock import AsyncMock, Mock
    from common import config
    from engine.memory import store

    service = scheduler_module.MemoryMaintenanceService
    root = config.PATHS.agent_dir / "projects"
    first, queued, last = (root / (key * 64) / "memory" for key in "abc")
    for path in (first, queued, last):
        service.request_compilation(path)
    original = tmp_path / "original"
    peer = tmp_path / "peer"
    service.request_compilation(peer)
    visited = []

    async def maintain(path, services):
        visited.append(path)
        if path == first:
            if change in ("moved", "replaced", "link"):
                queued.rename(original)
                if change == "replaced":
                    service.request_compilation(queued)
                if change == "link":
                    queued.symlink_to(peer, target_is_directory=True)
            elif change == "evidence":
                (queued / "recent.jsonl").symlink_to(peer / "recent.jsonl")
            elif change == "marker":
                (queued / ".compile_retry_attempt").symlink_to(peer / "retry")
            elif change == "done":
                service._mark_completed("compile", queued)
            else:
                store._record_retry_attempt(queued, "compile")
        if path != queued:
            _complete_compilation(path, services)
        return True

    close = AsyncMock()
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=close))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", maintain)
    result = await scheduler_module.run_memory_maintenance_tick()
    assert visited == [first, last]
    close.assert_awaited_once()
    assert result is {"done": True, "cooldown": None}.get(change, False)
    assert service.needs_idle_tick(peer)
    if change == "moved":
        assert not queued.exists()
    if change == "replaced":
        assert service.needs_idle_tick(queued)
        await scheduler_module.run_memory_maintenance_tick()
        assert visited == [first, last, queued]


@pytest.mark.asyncio
@pytest.mark.parametrize("swap_at", ["scan", "dispatch"])
@pytest.mark.parametrize("due", [True, False])
async def test_store_swap_during_eligibility_is_not_dispatched(monkeypatch, tmp_path, swap_at, due):
    from unittest.mock import AsyncMock, Mock
    from common import config

    service = scheduler_module.MemoryMaintenanceService
    root = config.PATHS.agent_dir / "projects"
    queued, peer = (root / (key * 64) / "memory" for key in "ab")
    for path in (queued, peer):
        service.request_compilation(path)
    inspect = service.idle_tick_state
    inspections = 0

    def swap(path):
        nonlocal inspections
        if path == queued:
            inspections += 1
            if inspections == (1 if swap_at == "scan" else 2):
                queued.rename(tmp_path / "moved")
                queued.mkdir()
                if due:
                    service.request_compilation(queued)
        return inspect(path)

    tick = AsyncMock(side_effect=_complete_compilation)
    monkeypatch.setattr(service, "idle_tick_state", swap)
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock()))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    result = await scheduler_module.run_memory_maintenance_tick()
    assert result is False
    assert [call.args[0] for call in tick.await_args_list] == [peer]
    assert service.needs_idle_tick(queued) is due


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["next-window", "cancel"])
async def test_queue_pins_are_bounded_and_released(monkeypatch, cancel):
    import asyncio
    import os
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, Mock
    from common import config
    from engine.memory.projects import pin_memory_directory

    root = config.PATHS.agent_dir / "projects"
    paths = [root / f"{i:064x}" / "memory" for i in range(5)]
    for path in paths:
        scheduler_module.MemoryMaintenanceService.request_compilation(path)
    pinned, visits = {}, []
    high_water = 0

    @contextmanager
    def tracked(path):
        nonlocal high_water
        with pin_memory_directory(path) as pair:
            pinned[path] = pair[1]
            high_water = max(high_water, len(pinned))
            try:
                yield pair
            finally:
                del pinned[path]

    async def maintain(path, services):
        visits.append(path)
        if path == paths[0]:
            assert paths[1] in pinned
            assert os.path.samestat(os.fstat(pinned[paths[1]]), paths[1].stat())
        if cancel:
            raise asyncio.CancelledError
        return _complete_compilation(path, services)

    close = AsyncMock()
    monkeypatch.setattr(scheduler_module, "_PIN_LIMIT", 2, raising=False)
    monkeypatch.setattr(scheduler_module, "pin_memory_directory", tracked, raising=False)
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=close))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", maintain)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await scheduler_module.run_memory_maintenance_tick()
    else:
        assert await scheduler_module.run_memory_maintenance_tick() is True
    assert visits == (paths[:1] if cancel else paths)
    assert high_water == 2 and not pinned
    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_replaced_store_during_hook_handoff_does_not_receive_a_lock(monkeypatch, tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from common import config

    path = config.PATHS.agent_dir / "projects" / ("a" * 64) / "memory"
    service = scheduler_module.MemoryMaintenanceService(Mock())
    service.request_compilation(path)
    compile_batch = AsyncMock(return_value=True)
    monkeypatch.setattr(type(service), "_compile_batch", compile_batch)

    async def dispatch(memory, services):
        memory.rename(tmp_path / "before-handoff")
        service.request_compilation(memory)
        return await asyncio.create_task(service.run_idle_maintenance(memory))

    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock()))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", dispatch)
    assert await scheduler_module.run_memory_maintenance_tick() is False
    compile_batch.assert_not_awaited()
    assert not (path / ".maintenance.lock").exists()
    assert service.needs_idle_tick(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["discovery", "initial", "recheck"])
async def test_scan_fault_is_local_and_cannot_clear_retry_warning(monkeypatch, failure):
    from unittest.mock import AsyncMock, Mock
    from common import config
    from engine.memory import projects

    service = scheduler_module.MemoryMaintenanceService
    root = config.PATHS.agent_dir / "projects"
    bad, healthy = (root / (key * 64) / "memory" for key in ("a", "b"))
    for path in (bad, healthy):
        service.request_compilation(path)
    tick = AsyncMock(side_effect=_complete_compilation)
    close = AsyncMock()
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=close))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    progress = scheduler_module.SchedulerProgress(memory_failures=2)
    locate, inspect = projects._safe_project_path, service.idle_tick_state

    def locate_project(profile, key):
        if key == bad.parent.name and failure == "discovery":
            raise PermissionError("unreadable project directory")
        return locate(profile, key)

    def inspect_project(path):
        if path == bad and (failure == "initial" or (failure == "recheck" and close.await_count)):
            raise PermissionError("unreadable maintenance marker")
        return inspect(path)

    with monkeypatch.context() as faults:
        faults.setattr(projects, "_safe_project_path", locate_project)
        faults.setattr(service, "idle_tick_state", inspect_project)
        await scheduler_module._maintain(progress)
    assert not service.needs_idle_tick(healthy), "one inaccessible project starved a healthy peer"
    assert service.needs_idle_tick(bad) == (failure != "recheck")
    assert progress.state() == "memory_retrying" and progress.memory_failures == 3
    close.assert_awaited_once()
    await scheduler_module._maintain(progress)
    assert progress.state() == "running"
    assert sorted(call.args[0] for call in tick.await_args_list) == [bad, healthy]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", ["missing", "file", "redirected"])
async def test_unusable_project_index_is_not_an_empty_scan(monkeypatch, tmp_path, index):
    from unittest.mock import Mock
    from common import config

    projects = config.PATHS.agent_dir / "projects"
    projects.parent.mkdir(parents=True, exist_ok=True)
    if index == "file":
        projects.write_text("not a directory", encoding="utf-8")
    elif index == "redirected":
        target = tmp_path / "unrelated"
        memory = target / ("f" * 64) / "memory"
        scheduler_module.MemoryMaintenanceService.request_compilation(memory)
        projects.symlink_to(target, target_is_directory=True)

    build = Mock(side_effect=AssertionError("no local maintenance is due"))
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", build)
    progress = scheduler_module.SchedulerProgress(memory_failures=2)
    await scheduler_module._maintain(progress)
    build.assert_not_called()
    assert progress.memory_failures == (0 if index == "missing" else 3)
    if index == "redirected":
        assert (memory / ".compile_pending").is_file()


@pytest.mark.asyncio
async def test_two_scan_errors_count_once_and_do_not_skip_another_project(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from common import config

    root = config.PATHS.agent_dir / "projects"
    first, healthy, last = (root / (key * 64) / "memory" for key in "abc")
    (first / ".dream_counter").mkdir(parents=True)
    scheduler_module.MemoryMaintenanceService.request_compilation(healthy)
    last.mkdir(parents=True)
    (last / ".compile_pending").symlink_to(first / "missing")
    tick = AsyncMock(side_effect=_complete_compilation)
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock()))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    progress = scheduler_module.SchedulerProgress()
    await scheduler_module._maintain(progress)
    assert progress.memory_failures == 1
    tick.assert_awaited_once()
    assert tick.await_args.args[0] == healthy


@pytest.mark.asyncio
async def test_only_unreadable_project_does_not_build_services(monkeypatch):
    from unittest.mock import Mock
    from common import config

    path = config.PATHS.agent_dir / "projects" / ("a" * 64) / "memory"
    path.mkdir(parents=True)
    (path / ".compile_counter").mkdir()
    build = Mock(side_effect=AssertionError("no readable work to run"))
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", build)
    progress = scheduler_module.SchedulerProgress(memory_failures=2)
    await scheduler_module._maintain(progress)
    build.assert_not_called()
    assert progress.state() == "memory_retrying"
    assert (path / ".compile_counter").is_dir()


@pytest.mark.asyncio
async def test_clock_rollback_only_releases_the_project_with_a_future_attempt(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from engine.memory import store

    now = 1_800_000_000.0
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: now))
    skewed, cooling = tmp_path / "skewed", tmp_path / "cooling"
    for path in (skewed, cooling):
        scheduler_module.MemoryMaintenanceService.request_compilation(path)
    store._record_retry_attempt(skewed, "compile")
    now -= 3600
    store._record_retry_attempt(cooling, "compile")

    tick = AsyncMock(side_effect=_complete_compilation)
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: [cooling, skewed])
    monkeypatch.setattr(scheduler_module, "build_memory_maintenance_services", lambda: Mock(close=AsyncMock()))
    monkeypatch.setattr(scheduler_module, "run_memory_idle_tick", tick)
    progress = scheduler_module.SchedulerProgress(memory_failures=3)
    await scheduler_module._maintain(progress)
    tick.assert_awaited_once()
    assert tick.await_args.args[0] == skewed
    assert progress.state() == "memory_retrying"
    assert not (skewed / ".compile_retry_attempt").exists()

    now += store._RETRY_COOLDOWN_SECONDS
    await scheduler_module._maintain(progress)
    assert [call.args[0] for call in tick.await_args_list] == [skewed, cooling]
    assert progress.state() == "running"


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
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: [memory])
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
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: projects)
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
    monkeypatch.setattr(scheduler_module, "project_memory_dirs", lambda _, **kwargs: [first, second])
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
