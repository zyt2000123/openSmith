from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from fastapi import HTTPException

from engine.execution import EngineRequest, reply_with_runtime as engine_reply_with_runtime
from engine.observability.trace_store import _redact_secrets_in_text

from ..schemas.auto_task import (
    MAX_RETRIES_CAP,
    AutoTaskCreate,
    AutoTaskUpdate,
    AutoTaskOut,
    AutoTaskRunOut,
)
from ..infrastructure.repositories.auto_task_repo import ACTIVE_TASK_IDS, PLAN_FIELDS, AutoTaskRepo
from ..infrastructure.runtime_ownership import finish_cleanup
from ..infrastructure.repositories.agent_profile_repo import AgentProfileRepo
from ..infrastructure.repositories.session_repo import SessionRepo
from .engine_runtime import build_engine_runtime, load_runtime_identity_catalog
from ..utils.cron import next_task_time

log = logging.getLogger(__name__)
_RETRY_BASE_DELAY_SECONDS = 60
_MAX_RETRY_DELAY_SECONDS = 900
_LEASE_RENEW_INTERVAL_SECONDS = 60
# Transient renewal errors (SQLITE_BUSY, connection hiccups) are retried before
# the lease is treated as lost; an immediately-cancelled healthy run would leave
# the task to be re-executed after expiry (double cost).
_LEASE_RENEW_RETRIES = 3
# Safety net for a whole auto-task run.  Individual LLM requests and tool calls
# have their own timeouts; this caps a pathological multi-turn loop so a hung
# run cannot hold a _MAX_CONCURRENT_RUNS slot (and its lease) forever.
_TASK_EXECUTION_TIMEOUT_SECONDS = 1800
# Concurrent detached runs. Each one drives a full engine turn, so this is a cap
# on simultaneous LLM work, not on throughput: deferred tasks stay due.
_MAX_CONCURRENT_RUNS = 4
# Module-scoped, not an instance attribute: AutoTaskService is rebuilt per HTTP
# request and per scheduler tick, so an instance would drop its strong reference
# and let the event loop garbage-collect a run that is still going.
_BACKGROUND_RUNS: set[asyncio.Task] = set()
# A task cancelled before its first bytecode cannot run an async finally.
_UNSTARTED: dict[asyncio.Task, tuple[AutoTaskRepo, str, str]] = {}

# Reserved-but-not-yet-started slots.  start_auto_task checks len(_BACKGROUND_RUNS)
# against the cap and then awaits a DB claim before adding the task, so two
# concurrent triggers could both pass the check.  Reserving the slot BEFORE the
# first await closes that TOCTOU window.
_RESERVED_SLOTS = 0


def _reserve_run_slot() -> bool:
    global _RESERVED_SLOTS
    if _RESERVED_SLOTS + len(_BACKGROUND_RUNS) >= _MAX_CONCURRENT_RUNS:
        return False
    _RESERVED_SLOTS += 1
    return True


def _release_run_slot() -> None:
    global _RESERVED_SLOTS
    _RESERVED_SLOTS = max(0, _RESERVED_SLOTS - 1)


def _forget_background_run(job: asyncio.Task, task_id: str) -> None:
    """Release the finished job and retrieve its exception so asyncio stays quiet."""
    _BACKGROUND_RUNS.discard(job)
    _UNSTARTED.pop(job, None)
    ACTIVE_TASK_IDS.discard(task_id)
    if not job.cancelled() and job.exception() is not None:
        log.error("Detached auto task run failed", exc_info=job.exception())


def _redact_error_text(exc: BaseException) -> str:
    """Persist a failure reason without embedding credentials from error text.

    httpx/engine errors can echo the full request URL or provider response;
    strip the credential shapes the trace store redacts before the text is
    stored and later served to any authenticated caller.
    """
    return _redact_secrets_in_text(str(exc))[:500]


async def cancel_background_runs() -> None:
    """Cancel detached runs at shutdown.

    Each active run attempts to record cancellation and release its own lease.
    Startup and later scheduler polls recover expired leases after a hard exit.
    """
    jobs = list(_BACKGROUND_RUNS)
    unstarted = list(_UNSTARTED.values())
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)
    for repo, task_id, token in unstarted:
        try:
            await repo.release_unstarted(task_id, token)
        except Exception:
            log.exception("Failed to release unstarted reservation %s", task_id)


class AutoTaskService:

    def __init__(
        self,
        auto_task_repo: AutoTaskRepo,
        agent_profile_repo: AgentProfileRepo,
        session_repo: SessionRepo,
    ) -> None:
        self.repo = auto_task_repo
        self.agent_profile_repo = agent_profile_repo
        self.session_repo = session_repo

    # ── CRUD ──

    async def create_auto_task(
        self, agent_id: str, body: AutoTaskCreate
    ) -> AutoTaskOut:
        profile = await self.agent_profile_repo.get(agent_id)
        if profile is None:
            raise HTTPException(404, "Agent profile not found")

        next_run = self._require_next_run(body.trigger_type, body.trigger_config)

        row = await self.repo.create(agent_id, {
            **body.model_dump(),
            "next_run_at": next_run,
        })
        return AutoTaskOut(**row)

    async def list_auto_tasks(self, agent_id: str) -> list[AutoTaskOut]:
        rows = await self.repo.list_by_agent(agent_id)
        return [AutoTaskOut(**r) for r in rows]

    async def get_auto_task(self, agent_id: str, task_id: str) -> AutoTaskOut:
        row = await self.repo.get(task_id)
        if row is None or row["agent_id"] != agent_id:
            raise HTTPException(404, "Auto task not found")
        return AutoTaskOut(**row)

    async def update_auto_task(
        self, agent_id: str, task_id: str, body: AutoTaskUpdate
    ) -> AutoTaskOut:
        existing = await self.repo.get(task_id)
        if existing is None or existing["agent_id"] != agent_id:
            raise HTTPException(404, "Auto task not found")

        updates = body.model_dump(exclude_none=True)

        # Recalculate next_run_at if trigger changed
        new_type = updates.get("trigger_type", existing["trigger_type"])
        new_config = updates.get("trigger_config", existing["trigger_config"])
        plan_changed = any(key in updates and updates[key] != existing.get(key) for key in PLAN_FIELDS)
        attempts = existing.get("retry_count", 0)
        cancel_retry = attempts and (plan_changed or updates.get("max_retries", MAX_RETRIES_CAP) < attempts)
        if "trigger_type" in updates or "trigger_config" in updates or cancel_retry:
            updates["next_run_at"] = self._require_next_run(new_type, new_config)
        if plan_changed or cancel_retry:
            updates["retry_count"] = 0

        row = await self.repo.update(task_id, updates, expected=existing)
        if row is None:
            if await self.repo.get(task_id) is not None:
                raise HTTPException(409, "Task schedule changed. Reload it before applying this edit.")
            raise HTTPException(404, "Auto task not found")
        return AutoTaskOut(**row)

    async def delete_auto_task(self, agent_id: str, task_id: str) -> None:
        row = await self.repo.get(task_id)
        if row is None or row["agent_id"] != agent_id:
            raise HTTPException(404, "Auto task not found")
        deleted = await self.repo.delete(task_id)
        if not deleted:
            if await self.repo.get(task_id) is not None:
                raise HTTPException(409, "Task is running or has an undelivered reply. Retry after it finishes.")
            raise HTTPException(404, "Auto task not found")

    # ── Trigger / Run ──

    async def trigger_auto_task(self, agent_id: str, task_id: str) -> AutoTaskRunOut:
        """Accept one run of an auto task; the run itself proceeds in the background."""
        task = await self.repo.get(task_id)
        if task is None or task["agent_id"] != agent_id:
            raise HTTPException(404, "Auto task not found")
        if not _reserve_run_slot():
            raise HTTPException(
                429, "Too many auto tasks are already running; try again later"
            )
        try:
            started = await self._start_claimed(task)
        finally:
            _release_run_slot()
        if started is None:
            raise HTTPException(409, "Auto task is already running")
        return started

    async def start_auto_task(self, task: dict) -> AutoTaskRunOut | None:
        """Claim the task, then detach execution. None means another worker owns it.

        The claim and the run row are written synchronously so the caller learns
        at once whether it won and gets a run id to poll, while the engine turn
        never holds an HTTP request or a scheduler tick open.  That turn renews a
        15-minute lease, so it is expected to outlive any request timeout.

        The concurrency cap is enforced here (not just in tick) so a manual
        trigger cannot start more detached runs than a scheduled tick would.
        The slot is reserved before the first await so concurrent triggers
        cannot both pass the cap check (TOCTOU).
        """
        if not _reserve_run_slot():
            return None
        try:
            return await self._start_claimed(task, due_at=task.get("next_run_at"))
        finally:
            _release_run_slot()

    async def _start_claimed(self, task: dict, *, due_at: str | None = None) -> AutoTaskRunOut | None:
        """Claim and detach; the caller already holds a reserved run slot."""
        task_id = task["id"]
        if task_id in ACTIVE_TASK_IDS:
            return None
        ACTIVE_TASK_IDS.add(task_id)
        detached = False
        try:
            claim = await self.repo.claim_for_run(task, due_at=due_at)
            if claim is None:
                return None
            current, token, run = claim
            job = asyncio.create_task(self._execute(current, run, token))
            _BACKGROUND_RUNS.add(job)
            _UNSTARTED[job] = self.repo, task_id, token
            job.add_done_callback(lambda done: _forget_background_run(done, task_id))
            detached = True
            return AutoTaskRunOut(**run)
        finally:
            if not detached:
                ACTIVE_TASK_IDS.discard(task_id)

    async def _execute(self, task: dict, run: dict, lease_token: str) -> AutoTaskRunOut | None:
        """Only failures before an engine result are eligible for execution retries."""
        task_id = task["id"]
        agent_id = task["agent_id"]
        _UNSTARTED.pop(asyncio.current_task(), None)
        session_id = uuid.uuid4().hex[:12]
        entered = False

        # If the lease is lost mid-run (renewal failed: another worker reclaimed
        # the task, or the process is shutting down) the engine turn MUST stop:
        # continuing would duplicate side effects and double LLM billing while a
        # second worker executes the same instruction.
        current_task = asyncio.current_task()
        lease_renewal = asyncio.create_task(
            self._renew_lease_until_finished(
                task_id, lease_token, on_lost=current_task.cancel
            )
        )

        try:
            profile = await self.agent_profile_repo.get(agent_id)
            profile_name = profile["name"] if profile else "Agent"
            working_dir = task.get("working_dir")
            if not isinstance(working_dir, str) or not working_dir.strip():
                raise RuntimeError(
                    "auto task has no working directory; update the task before running it"
                )

            identity_id = load_runtime_identity_catalog().resolve(
                task["instruction"]
            ).identity_id
            runtime, services = build_engine_runtime(agent_id, profile_name, session_id=session_id)
            entered = await self.repo.enter_run(task, run["id"], lease_token, session_id, identity_id)
            if not entered:
                # The instruction, working directory or schedule changed after
                # claim. Leave any still-due work to a fresh poll.
                await self.repo.release_unstarted(task_id, lease_token)
                return None
            try:
                result = await asyncio.wait_for(
                    engine_reply_with_runtime(
                        EngineRequest(
                            message=task["instruction"],
                            identity_id=identity_id,
                            working_dir=working_dir,
                        ),
                        runtime,
                        services,
                    ),
                    timeout=_TASK_EXECUTION_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                raise RuntimeError(
                    f"auto task timed out after {_TASK_EXECUTION_TIMEOUT_SECONDS}s"
                ) from None
        except asyncio.CancelledError:
            if entered:
                await finish_cleanup(self._record_outcome(
                    task, run, lease_token, error="auto task interrupted", cancelled=True,
                ))
            else:
                await finish_cleanup(self.repo.release_unstarted(
                    task_id, lease_token, cancelled_before_dispatch=session_id,
                ))
            raise
        except Exception as exc:
            log.exception("Auto task %s failed", task_id)
            return await finish_cleanup(self._record_outcome(
                task, run, lease_token, error=_redact_error_text(exc),
            ))
        else:
            # Keep delivery and lease bookkeeping outside the execution retry
            # handler. A late cancellation must join the save before shutdown.
            return await finish_cleanup(self._record_outcome(
                task, run, lease_token, output=result.text, session_id=session_id,
            ))
        finally:
            lease_renewal.cancel()
            try:
                await lease_renewal
            except asyncio.CancelledError:
                pass

    async def _record_outcome(
        self, task: dict, run: dict, token: str, *,
        output: str = "", session_id: str | None = None,
        error: str | None = None, cancelled: bool = False,
    ) -> AutoTaskRunOut:
        """Persist one terminal result, then deliver it and advance this lease."""
        task_id = task["id"]
        status = "completed" if error is None else "failed"
        # The saved output and pending destination form one durable record.
        # If this write fails, leave the entered lease for conservative
        # recovery. Never retry a successful engine call to repair storage.
        for attempt in range(2):
            try:
                finished = await self.repo.finish_run(
                    run["id"], status, output, error=error, auto_task_id=task_id,
                    lease_token=token, delivery_session_id=session_id,
                )
                if finished is None:
                    finished = await self.repo.finish_run(
                        run["id"], status, output, error=error, force=True,
                        delivery_session_id=session_id,
                    )
                break
            except Exception:
                if attempt:
                    raise
                log.exception("Retrying storage of auto task result %s", run["id"])
        if finished is None:
            raise RuntimeError("Auto task run no longer exists")
        if finished.get("delivery_pending"):
            try:
                await self.session_repo.deliver_reply(run["id"])
                finished["delivery_pending"] = False
            except Exception:
                log.exception("Auto task %s reply is pending delivery", task_id)

        for attempt in range(2):
            try:
                await self._release_lease(task, token, status, cancelled=cancelled)
                break
            except Exception:
                log.exception("Failed to release auto task %s after %s", task_id, status)
                if attempt:
                    log.warning("Auto task %s will be reconciled on lease expiry", task_id)
        return AutoTaskRunOut(**finished)

    async def _release_lease(self, task: dict, token: str, outcome: str, *, cancelled: bool) -> None:
        task_id = task["id"]
        # Compare-and-swap covers edits even between reading the latest plan
        # and writing the next slot. Never write a stale retry limit or time.
        for _ in range(3):
            current = await self.repo.get(task_id)
            if not current or current.get("lease_token") != token:
                return
            trigger = current["trigger_type"]
            retry = 0
            status = "idle"
            if outcome == "failed" and not cancelled:
                status = "failed"
                limit = min(MAX_RETRIES_CAP, max(0, int(current.get("max_retries", 2))))
                attempt = int(current.get("retry_count", 0)) + 1
                # A retry belongs to the failed instruction and slot. An edit
                # must never run a new instruction early on the old backoff.
                unchanged = all(task.get(key) == current.get(key) for key in PLAN_FIELDS)
                if unchanged and trigger != "manual" and current.get("enabled", True) and attempt <= limit:
                    retry, status = attempt, "idle"
            next_run = (self._retry_next_run(retry) if retry
                        else self._calc_next_run(trigger, current["trigger_config"]))
            if await self.repo.finish_task(
                task_id, status, next_run, token, retry_count=retry, expected=current,
            ):
                return
        log.warning("Auto task %s schedule kept changing; retaining the live plan", task_id)

    async def list_runs(self, agent_id: str, task_id: str) -> list[AutoTaskRunOut]:
        row = await self.repo.get(task_id)
        if row is None or row["agent_id"] != agent_id:
            raise HTTPException(404, "Auto task not found")
        rows = await self.repo.list_runs(task_id)
        return [AutoTaskRunOut(**r) for r in rows]

    # ── Scheduler entry point ──

    async def tick(self) -> int:
        """Called by the scheduler. Start all due tasks. Returns the count started.

        Starting is not running: awaiting each task here let one slow engine turn
        block every other due task, the memory maintenance that follows, and the
        next tick.  The old return value counted due rows rather than claims.
        """
        failed = 0
        for run_id in await self.repo.pending_deliveries():
            try:
                await self.session_repo.deliver_reply(run_id)
            except Exception:
                failed += 1
                log.exception("Scheduled reply delivery failed for run %s", run_id)
        due = await self.repo.list_due_tasks()
        started = 0
        for index, task in enumerate(due):
            if len(_BACKGROUND_RUNS) >= _MAX_CONCURRENT_RUNS:
                # Deferred, not dropped: an unclaimed task stays due, so a later
                # tick picks it up once a slot frees.
                log.info(
                    "Scheduler deferred %d due task(s); %d already running",
                    len(due) - index,
                    len(_BACKGROUND_RUNS),
                )
                break
            try:
                if await self.start_auto_task(task) is not None:
                    started += 1
            except Exception:
                failed += 1
                log.exception("Scheduler failed to start task %s", task["id"])
        if failed:
            # Finish attempting other tasks before propagating the partial
            # failure to SchedulerProgress. Empty or saturated polls are fine.
            raise RuntimeError(f"Scheduler had {failed} dispatch or delivery error(s), {started} started")
        return started

    async def _renew_lease_until_finished(
        self, task_id: str, lease_token: str, on_lost: Callable[[], None]
    ) -> None:
        """Keep ownership alive while an LLM/tool run outlives the initial lease.

        Losing the lease mid-run means another worker owns the task now; call
        ``on_lost`` so the owner cancels the engine turn instead of continuing.
        A renewal error is retried before being treated as loss: a transient DB
        hiccup must not cancel a healthy run whose lease still holds (the task
        would later be re-executed, doubling cost).
        """
        renewal_errors = 0
        try:
            while True:
                await asyncio.sleep(_LEASE_RENEW_INTERVAL_SECONDS)
                try:
                    renewed = await self.repo.renew_lease(task_id, lease_token)
                except Exception:
                    # A transient DB error (SQLITE_BUSY, a lock, a closed
                    # connection) is NOT proof the lease was lost; retry a few
                    # times before treating it as loss.  Treating a hiccup as
                    # loss would cancel a healthy run whose lease still holds,
                    # and the task would later be re-executed (double cost).
                    renewal_errors += 1
                    if renewal_errors <= _LEASE_RENEW_RETRIES:
                        log.warning(
                            "Auto task %s lease renewal error (%d/%d); retrying",
                            task_id,
                            renewal_errors,
                            _LEASE_RENEW_RETRIES,
                        )
                        continue
                    log.exception(
                        "Auto task %s lease renewal failed; treating the lease as lost",
                        task_id,
                    )
                    on_lost()
                    return
                renewal_errors = 0
                if not renewed:
                    log.warning("Auto task %s lease was lost while running", task_id)
                    on_lost()
                    return
        except asyncio.CancelledError:
            raise

    # ── helpers ──

    @classmethod
    def _calc_next_run(cls, trigger_type: str, trigger_config: str) -> str | None:
        """Tolerant: _execute reschedules from a stored row it cannot reject."""
        try:
            return next_task_time(trigger_type, trigger_config)
        except (ValueError, TypeError, OverflowError):
            return None

    @classmethod
    def _require_next_run(cls, trigger_type: str, trigger_config: str) -> str | None:
        """Reject a trigger the scheduler could never fire.

        list_due_tasks skips a NULL next_run_at, so storing the None that
        _calc_next_run returns for an unparseable or unsatisfiable expression
        creates a task that silently never runs. Only the write paths validate:
        _execute stays tolerant so one bad legacy row cannot break its own run
        bookkeeping.
        """
        try:
            return next_task_time(trigger_type, trigger_config)
        except (ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(422, f"invalid {trigger_type} trigger_config: {exc}") from exc

    @staticmethod
    def _retry_next_run(attempt: int) -> str:
        delay = min(
            _RETRY_BASE_DELAY_SECONDS * (2 ** max(0, attempt - 1)),
            _MAX_RETRY_DELAY_SECONDS,
        )
        return (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
