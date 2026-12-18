"""Background scheduler that ticks every 60 seconds to run due auto tasks."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import monotonic

from common import config as common_config
from engine.execution import run_memory_idle_tick
from engine.memory.maintenance import MemoryMaintenanceService
from engine.memory.projects import project_memory_dirs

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


async def run_memory_maintenance_tick(progress: SchedulerProgress | None = None) -> bool | None:
    """False on failure, None while work remains deferred, True on full recovery."""
    def pending_projects():
        due = []
        deferred = False
        for path in project_memory_dirs(common_config.PATHS.agent_dir):
            state = MemoryMaintenanceService.idle_tick_state(path)
            if state in ("ready", "mixed"):
                due.append(path)
            if state in ("deferred", "mixed"):
                deferred = True
        return due, deferred

    due, deferred = await asyncio.to_thread(pending_projects)
    if not due:
        return None if deferred else True
    services = build_memory_maintenance_services()
    completed = True
    try:
        for memory_dir in due:
            if progress is not None:
                progress.memory_since = monotonic()
            try:
                if not await run_memory_idle_tick(memory_dir, services):
                    completed = False
            except Exception:
                completed = False
                log.exception("Project memory maintenance failed for %s", memory_dir.parent.name)
    finally:
        # Closing is a new progress boundary. Don't attribute a slow project's
        # time to its cleanup, but keep monitoring until close actually finishes.
        if progress is not None:
            progress.memory_since = monotonic()
        await finish_cleanup(services.close())
    if not completed:
        return False
    # Another turn can start a retry cooldown after discovery. Successful
    # bounded batches can also leave evidence for the next poll. Only clear
    # prior warnings once the updated markers show no remaining work.
    remaining, deferred = await asyncio.to_thread(pending_projects)
    return None if remaining or deferred else True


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
