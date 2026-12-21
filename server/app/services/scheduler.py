"""Background scheduler that ticks every 60 seconds to run due auto tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from common import config as common_config
from engine.execution import run_memory_idle_tick
from engine.memory.maintenance import MemoryMaintenanceService
from engine.memory.projects import (
    expect_memory_directory,
    memory_directory_id,
    pin_memory_directory,
    project_memory_dirs,
)

from .auto_task_service import AutoTaskService
from .engine_runtime import build_memory_maintenance_services
from ..infrastructure.repositories.auto_task_repo import AutoTaskRepo
from ..infrastructure.repositories.agent_profile_repo import AgentProfileRepo
from ..infrastructure.repositories.session_repo import SessionRepo
from ..infrastructure.runtime_ownership import finish_cleanup

log = logging.getLogger(__name__)

TICK_INTERVAL = 60  # seconds
_POLL_LIMIT = 3 * TICK_INTERVAL
_RETRY_LIMIT = 3
# A single project can legitimately spend 15 minutes each on compilation
# and Dream. Allow another five minutes for lock waits and cleanup.
_MEMORY_LIMIT = 35 * 60
_PIN_LIMIT = 32


@dataclass(slots=True)
class SchedulerProgress:
    """One lifespan's monotonic checkpoints, never project or exception data."""

    last_poll: float = field(default_factory=lambda: monotonic())
    failures: int = 0
    memory_since: float | None = None
    memory_failures: int = 0

    def state(self) -> str:
        now = monotonic()
        if now - self.last_poll >= _POLL_LIMIT:
            return "dispatch_overdue"
        if self.failures >= _RETRY_LIMIT:
            return "retrying"
        if self.memory_since is not None and now - self.memory_since >= _MEMORY_LIMIT:
            return "memory_overdue"
        if self.memory_failures >= _RETRY_LIMIT:
            return "memory_retrying"
        return "running"


def _build_service() -> AutoTaskService:
    return AutoTaskService(AutoTaskRepo(), AgentProfileRepo(), SessionRepo())


@dataclass(frozen=True, slots=True)
class _PendingStore:
    path: Path
    identity: tuple[int, int]

    def inspect(self) -> str:
        # A swap during a marker read can also produce a false idle result.
        with expect_memory_directory(self.path, self.identity):
            state = MemoryMaintenanceService.idle_tick_state(self.path)
            memory_directory_id(self.path)
            return state


@dataclass(slots=True)
class _MaintenanceScan:
    failed: bool = False
    pending: bool = False

    def report(self, key: str, error: Exception) -> None:
        self.failed = True
        log.warning("Memory scan skipped project %s (%s)", key, type(error).__name__)

    def paths(self) -> Iterator[Path]:
        return iter(project_memory_dirs(common_config.PATHS.agent_dir, on_error=self.report))

    def collect(self, paths: Iterator[Path], pins: ExitStack | None = None) -> list[_PendingStore]:
        """Retain pins only for queued work. A final status scan queues nothing."""
        due = []
        for path in paths:
            try:
                with ExitStack() as candidate:
                    identity, _ = candidate.enter_context(pin_memory_directory(path))
                    store = _PendingStore(path, identity)
                    state = store.inspect()
                    if state != "idle":
                        self.pending = True
                    if pins is not None and state in ("ready", "mixed"):
                        pins.enter_context(candidate.pop_all())
                        due.append(store)
                        if len(due) == _PIN_LIMIT:
                            break
            except (OSError, RuntimeError, ValueError) as exc:
                self.report(path.parent.name, exc)
        return due

    def outcome(self) -> bool | None:
        if self.failed:
            return False
        return None if self.pending else True


async def _run_window(due: list[_PendingStore], services, progress: SchedulerProgress | None) -> bool:
    completed = True
    for store in due:
        if progress is not None:
            progress.memory_since = monotonic()
        try:
            if await asyncio.to_thread(store.inspect) not in ("ready", "mixed"):
                continue
            with expect_memory_directory(store.path, store.identity):
                if not await run_memory_idle_tick(store.path, services):
                    completed = False
        except Exception:
            completed = False
            log.exception("Project memory maintenance failed for %s", store.path.parent.name)
    return completed


async def run_memory_maintenance_tick(progress: SchedulerProgress | None = None) -> bool | None:
    """False on failure, None while work remains deferred, True on full recovery."""
    scan = _MaintenanceScan()
    paths = scan.paths()
    services = None
    try:
        while True:
            with ExitStack() as pins:
                # Join the thread before releasing its handles, even on cancel.
                due = await finish_cleanup(asyncio.to_thread(scan.collect, paths, pins))
                if not due:
                    break
                if services is None:
                    services = build_memory_maintenance_services()
                if not await _run_window(due, services, progress):
                    scan.failed = True
    finally:
        if services is not None:
            if progress is not None:
                progress.memory_since = monotonic()
            await finish_cleanup(services.close())
    if services is None or scan.failed:
        return scan.outcome()
    # Another turn can start a retry cooldown after discovery. Successful
    # bounded batches can also leave evidence for the next poll. Only clear
    # prior warnings once the updated markers show no remaining work.
    final = _MaintenanceScan()
    await asyncio.to_thread(final.collect, final.paths())
    return final.outcome()


async def run_scheduler_tick(*, include_memory: bool = True) -> int:
    """Standalone callers await both jobs; the live scheduler owns them separately."""
    count = await _build_service().tick()
    if include_memory and await run_memory_maintenance_tick() is False:
        log.warning("Scheduler memory maintenance did not complete")
    return count


async def _dispatch(progress: SchedulerProgress) -> None:
    try:
        count = await run_scheduler_tick(include_memory=False)
    except Exception:
        progress.failures += 1
        log.exception("Scheduler tick error")
    else:
        progress.failures = 0
        if count:
            log.info("Scheduler tick: started %d auto task(s)", count)
    progress.last_poll = monotonic()


async def _maintain(progress: SchedulerProgress) -> None:
    progress.memory_since = monotonic()
    try:
        completed = await run_memory_maintenance_tick(progress)
    except Exception:
        progress.memory_failures += 1
        log.exception("Scheduler memory maintenance failed")
    else:
        if completed is False:
            progress.memory_failures += 1
            log.warning("Scheduler memory maintenance did not complete")
        elif completed is True:
            progress.memory_failures = 0
    finally:
        progress.memory_since = None


async def run_scheduler(progress: SchedulerProgress | None = None) -> None:
    """One clock, at most one job of each kind. Shutdown joins both."""
    progress = progress or SchedulerProgress()
    log.info("Scheduler started (tick every %ds)", TICK_INTERVAL)
    async with asyncio.TaskGroup() as workers:
        poll: asyncio.Task[None] | None = None
        memory: asyncio.Task[None] | None = None
        while True:
            if poll is None or poll.done():
                poll = workers.create_task(_dispatch(progress), name="smith-task-poll")
            if memory is None or memory.done():
                memory = workers.create_task(_maintain(progress), name="smith-memory-maintenance")
            await asyncio.sleep(TICK_INTERVAL)
