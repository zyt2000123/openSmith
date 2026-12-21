import asyncio
import logging
import os
import re
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from common import config as common_config
from common.database import close_db, dedicated_connection
from engine.execution import RunObservationContext, RunStateError, RunStateStore
from engine.llm.observability import set_default_generation_sink
from engine.memory import MemoryMaintenanceService
from engine.observability import RunSummaryStore, finalize_interrupted_run
from engine.safety.tool_guard import close_audit_chains

from .infrastructure.auth import get_local_token, require_auth
from .infrastructure.database import get_app_db
from .infrastructure.runtime_ownership import claim_directory, finish_cleanup
from .routers import (
    agent,
    config,
    vault,
)
from .services.auto_task_service import cancel_background_runs
from .services.engine_runtime import close_shared_llm_clients, load_runtime_identity_catalog
from .services.scheduler import SchedulerProgress, run_scheduler
from .services.token_stats_service import TokenStatsService

logger = logging.getLogger(__name__)

_TERMINAL_RUN_STATUSES = frozenset({"completed", "incomplete", "failed", "cancelled"})


def _reconcile_startup_observability(
    state_store: RunStateStore,
    *,
    recovered_run_ids: list[str],
) -> None:
    """Close recovered runs and fill summaries lost between trace and summary IO."""
    list_states = getattr(state_store, "list_states", None)
    if not callable(list_states):
        # Keeps lightweight service doubles used by callers/tests compatible.
        return
    try:
        states = list_states()
        summaries = RunSummaryStore(common_config.PATHS.agent_dir)
    except (OSError, RunStateError):
        logger.warning("failed to enumerate run states for observability reconciliation", exc_info=True)
        return

    recovered = set(recovered_run_ids)
    for state in states:
        status = getattr(state.status, "value", str(state.status))
        if status not in _TERMINAL_RUN_STATUSES:
            continue
        # A recovered run needs a new terminal event even if a previous attempt
        # already had a summary.  Other terminal runs are revisited only when a
        # crash landed after the trace write but before the summary write.
        if state.run_id not in recovered and summaries.get(state.run_id) is not None:
            continue
        try:
            finalize_interrupted_run(
                RunObservationContext(
                    run_id=state.run_id,
                    agent_id=state.agent_id,
                    session_id=state.session_id,
                    identity_id=state.identity_id,
                    working_dir=state.working_dir,
                    forced_skill=state.forced_skill,
                    created_at=state.created_at,
                    profile_dir=common_config.PATHS.agent_dir,
                ),
                status=status,
                reason=state.reason,
                # 用 run 自己最后已知的时间，别盖成"刚刚"：保留策略按
                # finished_at 排序，把一个几个月前的 run 标成最新会让它排在
                # 所有真实 run 前面并把它们挤出保留窗 —— 升级后的第一次启动
                # 就能把用户全部观测历史抹成空壳。
                finished_at=state.updated_at,
            )
        except Exception:
            logger.warning(
                "failed to reconcile run observability during startup (run=%s)",
                state.run_id,
                exc_info=True,
            )


async def _sync_token_stats() -> None:
    """Backfill the /token dashboard, off the connection the requests use.

    Running it on the shared connection made it a request-path problem twice
    over: aiosqlite serialises one connection onto one worker thread, so the
    backfill's statements queued ahead of every request's, and on failure its
    ``rollback()`` also threw away writes other coroutines had executed but not
    yet committed — a user message could disappear with no error anywhere.
    """
    try:
        async with dedicated_connection() as backfill_db:

            async def provide_backfill_db():
                return backfill_db

            await TokenStatsService(provide_backfill_db).sync_from_traces()
    except Exception:
        logger.warning("failed to sync token statistics during startup", exc_info=True)


async def _prepare_runtime() -> None:
    get_local_token()
    await get_app_db()
    try:
        from .infrastructure.repositories.agent_profile_repo import AgentProfileRepo
        from .infrastructure.repositories.session_repo import SessionRepo
        from .services.session_service import SessionService

        cleaned_sides = await SessionService(SessionRepo(), AgentProfileRepo()).cleanup_stale_sides()
        if cleaned_sides:
            logger.info("cleaned up %d stale side session(s) on startup", len(cleaned_sides))
    except Exception:
        logger.warning("failed to clean up stale side sessions during startup", exc_info=True)
    load_runtime_identity_catalog(force=True)
    try:
        state_store = RunStateStore(common_config.PATHS.agent_dir)
        recovered = state_store.recover_interrupted()
        _reconcile_startup_observability(state_store, recovered_run_ids=recovered)
        if recovered:
            logger.warning("marked interrupted runs as resumable: %s", ", ".join(recovered))
    except (RunStateError, OSError):
        logger.warning("failed to recover interrupted runs during startup", exc_info=True)


async def _drain_tasks(*tasks: asyncio.Task) -> None:
    for task in tasks:
        task.cancel()
    # A failed scheduler must not let the exit stack release the profile
    # while its sibling is still closing a dedicated SQLite connection.
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


class DaemonStartup:
    """Separate shell consent to initialize data from readiness to serve jobs."""

    def __init__(self) -> None:
        self.confirmed = asyncio.Event()
        self.ready = asyncio.Event()
        self.activation: asyncio.Task[None] | None = None

    async def prepare(self) -> None:
        if self.activation is None:
            raise RuntimeError("Smith runtime is not accepting startup confirmation")
        self.confirmed.set()
        await self.activation


def _scheduler_state(task: asyncio.Task) -> str:
    if not task.done():
        return "running"
    if task.cancelled():
        return "cancelled"
    # Only publish fixed states: exception text can contain provider or user data.
    return "failed" if task.exception() is not None else "exited"


async def _activate_runtime(app: FastAPI, stack: AsyncExitStack, gate: DaemonStartup | None) -> None:
    if gate is not None:
        await gate.confirmed.wait()
    stack.push_async_callback(close_db)
    stack.callback(close_audit_chains)
    stack.push_async_callback(close_shared_llm_clients)
    await _prepare_runtime()
    # LIFO: final turns can enqueue memory work as automatic runs exit. Join
    # those tasks before closing their clients and releasing the directory.
    stack.push_async_callback(MemoryMaintenanceService.cancel_background_tasks, common_config.PATHS.agent_dir)
    stack.push_async_callback(cancel_background_runs)
    set_default_generation_sink(TokenStatsService().record_generation)
    stack.callback(set_default_generation_sink, None)

    async def after_ack(operation, *args):
        if gate is not None:
            await gate.ready.wait()
        await operation(*args)

    # Backfill uses a dedicated connection and must not delay health probes.
    stats = asyncio.create_task(after_ack(_sync_token_stats))
    progress = app.state.scheduler_progress = SchedulerProgress()
    stack.callback(delattr, app.state, "scheduler_progress")
    scheduler = asyncio.create_task(after_ack(run_scheduler, progress))
    app.state.scheduler_task = scheduler
    stack.callback(delattr, app.state, "scheduler_task")
    stack.push_async_callback(_drain_tasks, scheduler, stats)

    def report_exit(task: asyncio.Task) -> None:
        if getattr(app.state, "scheduler_task", None) is task and not app.state.stopping:
            logger.error("Smith scheduler %s unexpectedly; scheduled work has stopped", _scheduler_state(task))

    scheduler.add_done_callback(report_exit)


async def _shutdown_runtime(stack: AsyncExitStack, gate: DaemonStartup | None) -> None:
    try:
        if gate is not None and gate.activation is not None:
            # Join before unwinding: activation may still be registering cleanup
            # callbacks. The handoff guard may already have requested cancellation.
            if not gate.activation.cancelling():
                gate.activation.cancel()
            await asyncio.gather(gate.activation, return_exceptions=True)
            gate.activation = None
    finally:
        await stack.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Reserve the profile before answering probes. Until shell confirmation,
    # the provisional worker must not migrate SQLite or recover active runs.
    with claim_directory(common_config.PATHS.data_dir):
        stack = AsyncExitStack()
        app.state.stopping = False
        stack.callback(delattr, app.state, "stopping")
        gate = getattr(app.state, "daemon_startup", None)
        try:
            if gate is None:
                await _activate_runtime(app, stack, None)
            else:
                gate.activation = asyncio.create_task(_activate_runtime(app, stack, gate))
            yield
        finally:
            app.state.stopping = True
            await finish_cleanup(_shutdown_runtime(stack, gate))


app = FastAPI(title="Agent-Smith Server", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

def _pending_handoff() -> bool:
    gate = getattr(app.state, "daemon_startup", None)
    return gate is not None and not gate.ready.is_set()


async def _require_ready() -> None:
    # Run before require_auth: comparing a bearer can create the local token.
    if _pending_handoff():
        raise HTTPException(503, "Smith daemon startup is not yet confirmed")


for router in (agent.router, config.router, vault.router):
    app.include_router(router, dependencies=[Depends(_require_ready), Depends(require_auth)])


_STARTED_AT = time.time()
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_VENDORED = re.compile(r"[/\\](?:\.venv|site-packages|node_modules)[/\\]")


def _running_stale_code() -> bool:
    """Report whether any loaded source file is newer than this process.

    uvicorn imports each module once; editing the file afterwards changes
    nothing until a restart.  A shell that only probes the API shape cannot see
    that — every route still exists — so a fix could sit on disk for hours while
    the running server kept serving the code it started with.  Only
    already-imported files are considered, which is exactly the code in memory.
    """
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not path or not path.startswith(_REPO_ROOT):
            continue
        # The virtualenv lives inside the repo, so a prefix match alone counts
        # every third-party package as our own source: `uv sync` touching a
        # dependency would then read as "the working tree moved on", and the
        # shell would abandon a perfectly current server.
        if _VENDORED.search(path):
            continue
        try:
            if os.path.getmtime(path) > _STARTED_AT:
                return True
        except OSError:
            # A deleted or unreadable module file says nothing about staleness.
            continue
    return False


@app.get("/api/health")
async def health():
    # Two independent launcher concerns, both required: ``stale`` tells a shell
    # its server is running code older than the tree, and ``nonce`` echoes the
    # launcher-supplied value so a shell can tell its own process apart from a
    # foreign one that won the same port in a startup race.  Absent (a manually
    # started server) → null, which the launcher treats as "not mine".
    status, scheduler = "ok", "untracked"
    if getattr(app.state, "stopping", False):
        status, scheduler = "stopping", "stopping"
    elif _pending_handoff():
        status, scheduler = "starting", "waiting"
    elif (task := getattr(app.state, "scheduler_task", None)) is not None:
        scheduler = _scheduler_state(task) if task.done() else app.state.scheduler_progress.state()
        if scheduler != "running":
            status = "degraded"
    return {
        "status": status,
        "scheduler": scheduler,
        "version": "0.2.0",
        "started_at": _STARTED_AT,
        "stale": _running_stale_code(),
        "nonce": os.environ.get("SMITH_SERVER_NONCE") or None,
    }
