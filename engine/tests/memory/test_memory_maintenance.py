from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import engine.memory.maintenance as maintenance_module
from engine.memory.store import _COMPILE_INTERVAL
from engine.memory.maintenance import (
    MemoryLifecycleHooks,
    MemoryMaintenanceService,
)
from engine.execution.orchestration.lifecycle import (
    _ensure_memory_lifecycle_hooks,
    run_memory_idle_tick,
)
from engine.execution.orchestration.runtime import RuntimeServices
from engine.execution.hooks import HookManager, HookType
from engine.llm.client import ChatResponse
from engine.skill.registry import SkillRegistry
from engine.tool.registry import ToolRegistry

from _changeset_fixtures import changeset_add


class StaticLLM:
    def __init__(self, text: str | None = None) -> None:
        self.text = text
        self.messages: list[list[dict]] = []

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        prefix_cache_key: str | None = None,
    ) -> ChatResponse:
        self.messages.append(messages)
        if self.text is not None:
            return ChatResponse(text=self.text)
        prompt = messages[-1]["content"]
        if "`memory/durable.md`" in prompt:
            return ChatResponse(
                text=changeset_add(
                    "Active Work",
                    "- **Maintenance work** — 状态：进行中；下一步：继续；更新：2026-08-12。",
                    prompt,
                )
            )
        if "`context.md`" in prompt:
            return ChatResponse(
                text=changeset_add(
                    "Confirmed Preferences",
                    "- **Maintenance preference**: 中文回复。",
                    prompt,
                )
            )
        return ChatResponse(text="stable memory summary")


class PassReviewer(StaticLLM):
    def __init__(self) -> None:
        super().__init__(
            '{"pass": true, "hard_fail": [], "soft_fail": [], "feedback": ""}'
        )


class NudgeLLM(StaticLLM):
    """Return a strict periodic-nudge decision while retaining compiler fixtures."""

    def __init__(self, decision: str, *, durable_text: str | None = None) -> None:
        super().__init__()
        self.decision = decision
        self.durable_text = durable_text

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        prefix_cache_key: str | None = None,
    ) -> ChatResponse:
        if "Periodic Memory Nudge" in messages[-1]["content"]:
            self.messages.append(messages)
            return ChatResponse(text=self.decision)
        if self.durable_text is not None and "`memory/durable.md`" in messages[-1]["content"]:
            self.messages.append(messages)
            return ChatResponse(text=self.durable_text)
        return await super().chat(messages, tools, prefix_cache_key)


class FailingNudgeLLM(StaticLLM):
    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        prefix_cache_key: str | None = None,
    ) -> ChatResponse:
        if "Periodic Memory Nudge" in messages[-1]["content"]:
            raise RuntimeError("nudge provider unavailable")
        return await super().chat(messages, tools, prefix_cache_key)


def _record_turn_in_process(agent_dir: str, start) -> None:
    original_read_text = Path.read_text

    def delayed_counter_read(path: Path, *args, **kwargs) -> str:
        value = original_read_text(path, *args, **kwargs)
        if path.name == ".compile_counter":
            time.sleep(0.05)
        return value

    Path.read_text = delayed_counter_read  # type: ignore[method-assign]
    start.wait(timeout=5)
    result = asyncio.run(
        MemoryMaintenanceService(
            StaticLLM(),
            defer_maintenance=True,
        ).record_turn(
            Path(agent_dir),
            f"task-{os.getpid()}",
            "verified reply",
            had_tools=True,
        )
    )
    if not result:
        raise RuntimeError("record_turn failed")


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="requires a POSIX fork context",
)
def test_record_turn_serializes_counter_updates_across_processes(
    tmp_path: Path,
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / ".compile_counter").write_text("0", encoding="utf-8")
    (memory_dir / ".dream_counter").write_text("0", encoding="utf-8")
    process_count = 4
    context = multiprocessing.get_context("fork")
    start = context.Barrier(process_count)
    processes = [
        context.Process(
            target=_record_turn_in_process,
            args=(str(tmp_path), start),
        )
        for _ in range(process_count)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=10)

    assert [process.exitcode for process in processes] == [0] * process_count
    assert (memory_dir / ".compile_counter").read_text(encoding="utf-8") == "4"
    assert len(
        (memory_dir / "recent.jsonl").read_text(encoding="utf-8").splitlines()
    ) == process_count


def test_memory_after_turn_hook_records_and_compiles(tmp_path: Path) -> None:
    async def run() -> tuple[list[bool], StaticLLM]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / ".compile_counter").write_text(
        str(_COMPILE_INTERVAL - 1), encoding="utf-8"
    )
        llm = StaticLLM()
        hooks = HookManager()
        hooks.register(MemoryLifecycleHooks(
            MemoryMaintenanceService(llm, reviewer=PassReviewer())  # type: ignore[arg-type]
        ))

        results = await hooks.apply(
            "memory_after_turn_completed",
            HookType.PARALLEL,
            args=(tmp_path, "remember this", "tool-assisted reply", True),
        )
        return results, llm

    results, llm = asyncio.run(run())

    memory_dir = tmp_path / "memory"
    assert results == [True]
    assert (memory_dir / "recent.jsonl").is_file()
    assert (memory_dir / "durable.md").is_file()
    assert (memory_dir / ".compile_counter").read_text(encoding="utf-8") == "0"
    assert llm.messages


def test_explicit_toolless_preference_compiles_context_immediately(tmp_path: Path) -> None:
    result = asyncio.run(
        MemoryMaintenanceService(
            StaticLLM(),
            reviewer=PassReviewer(),
        ).record_turn(
            tmp_path,
            "以后默认用中文回答",
            "好的",
            had_tools=False,
        )
    )

    assert result is True
    assert (tmp_path / "context.md").is_file()
    assert (tmp_path / "memory" / "recent.jsonl").is_file()
    assert (tmp_path / "memory" / ".compile_counter").read_text(
        encoding="utf-8"
    ) == "0"


def test_memory_idle_hook_uses_same_maintenance_service(tmp_path: Path) -> None:
    async def run() -> list[bool]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "durable.md").write_text("small durable note", encoding="utf-8")
        hooks = HookManager()
        hooks.register(MemoryLifecycleHooks(MemoryMaintenanceService(StaticLLM())))  # type: ignore[arg-type]

        return await hooks.apply(
            "memory_idle_tick",
            HookType.PARALLEL,
            args=(memory_dir,),
        )

    results = asyncio.run(run())

    assert results == [True]


def test_idle_maintenance_retries_pending_work_without_running_below_threshold(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calls: list[str] = []

    async def fail_compile(self, memory_dir: Path) -> bool:
        calls.append("compile")
        return False

    async def run() -> tuple[bool, bool]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / ".compile_counter").write_text(
        str(_COMPILE_INTERVAL), encoding="utf-8"
    )
        service = MemoryMaintenanceService(StaticLLM())  # type: ignore[arg-type]
        first = await service.run_idle_maintenance(memory_dir)
        # A failed, due compilation remains pending; a future idle tick retries it.
        second = await service.run_idle_maintenance(memory_dir)
        return first, second

    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", fail_compile)
    first, second = asyncio.run(run())

    assert (first, second) == (False, False)
    assert calls == ["compile", "compile"]


def test_idle_maintenance_skips_work_that_is_not_pending(
    tmp_path: Path,
    monkeypatch,
) -> None:
    calls: list[str] = []

    async def unexpected_compile(self, memory_dir: Path) -> bool:
        calls.append("compile")
        return True

    async def unexpected_dream(self, memory_dir: Path) -> bool:
        calls.append("dream")
        return True

    async def run() -> bool:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / ".compile_counter").write_text("1", encoding="utf-8")
        (memory_dir / ".dream_counter").write_text("1", encoding="utf-8")
        return await MemoryMaintenanceService(StaticLLM()).run_idle_maintenance(memory_dir)  # type: ignore[arg-type]

    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", unexpected_compile)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_dream_unlocked", unexpected_dream)

    assert asyncio.run(run()) is True
    assert calls == []


def test_memory_compilation_timeout_does_not_block_lifecycle(tmp_path: Path, monkeypatch) -> None:
    import engine.memory.maintenance as memory_maintenance

    async def slow_compilation(*_args, **_kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(memory_maintenance, "_MEMORY_MAINTENANCE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("engine.memory.compile.run_compilation", slow_compilation)

    result = asyncio.run(
        MemoryMaintenanceService(StaticLLM()).run_compile(tmp_path / "memory")
    )

    assert result is False


@pytest.mark.asyncio
async def test_idle_hook_uses_maintenance_budget_without_extending_turn_hooks(tmp_path, monkeypatch):
    memory = tmp_path / "memory"
    MemoryMaintenanceService.request_compilation(memory)
    hooks = HookManager(timeout_seconds=0.01)
    services = RuntimeServices(StaticLLM(), ToolRegistry(), SkillRegistry(), hooks=hooks)

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.05)
        return {"results": {}, "errors": {}}

    monkeypatch.setattr("engine.memory.compile.run_compilation", slow)
    assert await run_memory_idle_tick(memory, services)
    assert not MemoryMaintenanceService.needs_idle_tick(memory)
    class OtherHook:
        async def other(self):
            await slow()

    hooks.register(OtherHook())
    assert await hooks.apply("other", HookType.PARALLEL, include_failures=True) == [False]


@pytest.mark.asyncio
async def test_idle_timeout_keeps_marker_and_backs_off(tmp_path, monkeypatch):
    from engine.memory.store import _in_retry_cooldown

    memory = tmp_path / "memory"
    MemoryMaintenanceService.request_compilation(memory)
    services = RuntimeServices(StaticLLM(), ToolRegistry(), SkillRegistry())

    async def stall(*args, **kwargs):
        await asyncio.Future()

    compile_job = AsyncMock(side_effect=stall)
    monkeypatch.setattr("engine.memory.compile.run_compilation", compile_job)
    monkeypatch.setattr(maintenance_module, "_MEMORY_MAINTENANCE_TIMEOUT_SECONDS", 0.01)
    assert not await asyncio.wait_for(run_memory_idle_tick(memory, services), 2)
    assert _in_retry_cooldown(memory, "compile")
    assert MemoryMaintenanceService.idle_tick_state(memory) == "deferred"
    assert await run_memory_idle_tick(memory, services)
    compile_job.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("view,signal", [("durable", "remember project "), ("context", "I prefer ")])
@pytest.mark.parametrize("over_budget", [True, False], ids=["two-batches", "concurrent-append"])
async def test_successful_compile_leaves_unconsumed_evidence_due(
    tmp_path, monkeypatch, view, signal, over_budget,
):
    from types import SimpleNamespace
    from engine.memory import compile as compiler
    from engine.memory.store import save_conversation_memory

    project = tmp_path / "agent" / "projects" / ("a" * 64)
    memory = project / "memory"
    service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(policy, target, *args, source, **kwargs):
        assert target == view
        calls.append(source)
        started.set()
        await release.wait()
        return SimpleNamespace(document=compiler._empty_view_document(policy, target), rounds=1, notes=[])

    monkeypatch.setattr(compiler, "_generate_view", generate)
    if over_budget:
        for name in ("Alpha", "Beta"):
            await save_conversation_memory(project, signal + name + "x" * 14_000, "ok", False)
        service.request_compilation(memory)
        release.set()
        assert await service.run_idle_maintenance(memory)
    else:
        try:
            assert await service.record_turn(project, signal + "Alpha", "ok", False)
            await asyncio.wait_for(started.wait(), 5)
            assert await service.record_turn(project, signal + "Beta", "ok", False)
        finally:
            release.set()
            await service.wait_for_pending_tasks(memory)

    assert compiler._read_offset(memory, view) == 1
    assert service.idle_tick_state(memory) == "ready"
    assert await service.run_idle_maintenance(memory)
    assert compiler._read_offset(memory, view) == 2
    assert service.idle_tick_state(memory) == "idle"
    assert len(calls) == 2 and "Alpha" in calls[0] and "Beta" in calls[1]


def test_memory_compilation_reports_partial_progress(
    tmp_path: Path,
    monkeypatch,
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "recent.jsonl").write_text(
        '{"task":"以后默认用中文回答","summary":"user preference acknowledged",'
        '"kind":"preference","scope":"user","evidence":"user_explicit",'
        '"timestamp":"' + datetime.now(timezone.utc).isoformat() + '"}\n',
        encoding="utf-8",
    )

    async def fail_durable(*_args, **_kwargs):
        raise RuntimeError("reviewer unavailable")

    monkeypatch.setattr("engine.memory.compile.compile_durable", fail_durable)

    result = asyncio.run(
        MemoryMaintenanceService(
            StaticLLM(),
            reviewer=PassReviewer(),
        ).run_compile(memory_dir)
    )

    # durable failed, so the lane is not complete — but the context layer that
    # did succeed must keep its output rather than being rolled back.
    assert result is False
    assert (tmp_path / "context.md").is_file()
    assert (memory_dir / ".compile_retry_attempt").exists()


def test_deferred_memory_maintenance_does_not_block_turn_and_can_be_drained(
    tmp_path: Path,
) -> None:
    async def run() -> tuple[bool, float, Path]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / ".compile_counter").write_text(
        str(_COMPILE_INTERVAL - 1), encoding="utf-8"
    )
        service = MemoryMaintenanceService(
            StaticLLM(),
            reviewer=PassReviewer(),
            defer_maintenance=True,
        )

        started = time.perf_counter()
        result = await service.record_turn(
            tmp_path,
            "tool task",
            "tool result",
            had_tools=True,
        )
        elapsed = time.perf_counter() - started
        await service.wait_for_pending_tasks(memory_dir)
        return result, elapsed, memory_dir

    result, elapsed, memory_dir = asyncio.run(run())

    assert result is True
    assert elapsed < 0.2
    assert (memory_dir / "durable.md").is_file()
    assert (memory_dir / ".compile_counter").read_text(encoding="utf-8") == "0"


def test_deferred_memory_maintenance_uses_background_llm(
    tmp_path: Path,
) -> None:
    async def run() -> tuple[StaticLLM, StaticLLM]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / ".compile_counter").write_text(
        str(_COMPILE_INTERVAL - 1), encoding="utf-8"
    )
        interactive = StaticLLM()
        background = StaticLLM()
        service = MemoryMaintenanceService(
            background,
            reviewer=PassReviewer(),
            defer_maintenance=True,
        )

        assert await service.record_turn(
            tmp_path,
            "tool task",
            "tool result",
            had_tools=True,
        ) is True
        await service.wait_for_pending_tasks(memory_dir)
        return interactive, background

    interactive, background = asyncio.run(run())

    assert not interactive.messages
    assert background.messages


def test_runtime_idle_tick_dispatches_memory_hook(tmp_path: Path) -> None:
    async def run() -> tuple[bool, RuntimeServices]:
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "durable.md").write_text("small durable note", encoding="utf-8")
        services = RuntimeServices(
            llm=StaticLLM(),  # type: ignore[arg-type]
            tool_registry=ToolRegistry(),
            skill_registry=SkillRegistry(),
        )

        ok = await run_memory_idle_tick(memory_dir, services)
        return ok, services

    ok, services = asyncio.run(run())

    assert ok is True
    assert services.hooks is not None


def test_shared_runtime_defers_heavy_memory_maintenance(tmp_path: Path) -> None:
    background = StaticLLM()
    services = RuntimeServices(
        llm=StaticLLM(),  # type: ignore[arg-type]
        tool_registry=ToolRegistry(),
        skill_registry=SkillRegistry(),
        background_llm=background,  # type: ignore[arg-type]
        owns_llm_clients=False,
    )

    _ensure_memory_lifecycle_hooks(services)

    assert services.hooks is not None
    handler = services.hooks._handlers[0]
    assert handler.maintenance.defer_maintenance is True
    assert handler.maintenance.llm is background


def test_memory_hook_rebinds_when_runtime_dependencies_change() -> None:
    first = StaticLLM()
    second = StaticLLM()
    services = RuntimeServices(
        llm=StaticLLM(),  # type: ignore[arg-type]
        tool_registry=ToolRegistry(),
        skill_registry=SkillRegistry(),
        background_llm=first,  # type: ignore[arg-type]
    )

    _ensure_memory_lifecycle_hooks(services)
    services.background_llm = second  # type: ignore[assignment]
    _ensure_memory_lifecycle_hooks(services)

    assert services.hooks is not None
    assert len(services.hooks._handlers) == 1
    assert services.hooks._handlers[0].maintenance.llm is second


# ── Deferred maintenance must be observable (dreaming indicator) ──


def test_maintenance_status_reports_idle_for_a_fresh_memory_dir(tmp_path):
    from engine.memory import memory_maintenance_status

    (tmp_path / "memory").mkdir()

    assert memory_maintenance_status(tmp_path / "memory") == {
        "compile": "idle",
        "dream": "idle",
        "topic_sync": "idle",
        "consecutive_failures": 0,
        "last_error": None,
    }


def test_maintenance_status_reports_pending_from_the_marker_file(tmp_path):
    from engine.memory import memory_maintenance_status
    from engine.memory.maintenance import MemoryMaintenanceService

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    MemoryMaintenanceService._mark_pending("dream", memory_dir)

    status = memory_maintenance_status(memory_dir)

    assert status["dream"] == "pending"
    assert status["compile"] == "idle"


@pytest.mark.asyncio
async def test_maintenance_status_reports_running_while_a_task_is_in_flight(tmp_path):
    from engine.memory import memory_maintenance_status
    from engine.memory.maintenance import MemoryMaintenanceService

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    release = asyncio.Event()

    async def blocked() -> None:
        await release.wait()

    key = (memory_dir.resolve(), "compile")
    task = asyncio.create_task(blocked())
    MemoryMaintenanceService._background_tasks[key] = task
    try:
        assert memory_maintenance_status(memory_dir)["compile"] == "running"
    finally:
        release.set()
        await task
        MemoryMaintenanceService._background_tasks.pop(key, None)

    assert memory_maintenance_status(memory_dir)["compile"] == "idle"


def test_maintenance_status_surfaces_a_trailing_failure_streak(tmp_path):
    """A pipeline stalled on provider errors must be visible, not just logged."""
    from engine.memory import memory_maintenance_status
    from engine.memory.history import append_memory_history

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    append_memory_history(memory_dir, target="recent", policy_version=1, status="written")
    for _ in range(3):
        append_memory_history(
            memory_dir,
            target="recent",
            policy_version=1,
            status="failed",
            error="LLMResponseError: LLM request failed (HTTP 401) after 1 attempt(s).",
        )

    status = memory_maintenance_status(memory_dir)

    assert status["consecutive_failures"] == 3
    assert "401" in status["last_error"]


def test_failure_streak_ends_at_the_newest_successful_operation(tmp_path):
    from engine.memory import memory_maintenance_status
    from engine.memory.history import append_memory_history

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    append_memory_history(
        memory_dir, target="recent", policy_version=1, status="failed", error="boom"
    )
    append_memory_history(memory_dir, target="recent", policy_version=1, status="written")

    status = memory_maintenance_status(memory_dir)

    assert status["consecutive_failures"] == 0
    assert status["last_error"] is None


# ---------------------------------------------------------------------------
# Maintenance retry backoff
# ---------------------------------------------------------------------------

_DREAM_DOC = """# Durable Project Memory

## Confirmed Facts
- **Storage**: {detail}

## Decisions

## Reusable Procedures

## Known Pitfalls
"""


@pytest.mark.parametrize("name", [".compile_pending", ".dream_counter", ".compile_retry_attempt"])
def test_idle_scan_rejects_redirected_maintenance_metadata(tmp_path, name):
    memory = tmp_path / "memory"
    memory.mkdir()
    if name.endswith("retry_attempt"):
        MemoryMaintenanceService.request_compilation(memory)
    target = tmp_path / "other-project"
    target.write_text("1", encoding="ascii")
    (memory / name).symlink_to(target)
    with pytest.raises(OSError):
        MemoryMaintenanceService.idle_tick_state(memory)
    assert target.read_text(encoding="ascii") == "1"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
@pytest.mark.parametrize("name", [".compile_counter", ".dream_retry_attempt"])
def test_scan_does_not_wait_for_a_marker_writer(tmp_path, name):
    # Use a disposable interpreter: cancelling to_thread cannot interrupt a
    # blocking FIFO open, even when the caller has its own asyncio timeout.
    import subprocess
    import sys

    memory = tmp_path / "memory"
    memory.mkdir()
    if name.endswith("retry_attempt"):
        MemoryMaintenanceService._mark_pending("dream", memory)
    os.mkfifo(memory / name, 0o600)
    code = """
from pathlib import Path
import sys
from engine.memory.maintenance import MemoryMaintenanceService
try:
    MemoryMaintenanceService.idle_tick_state(Path(sys.argv[1]))
except OSError:
    sys.exit(0)
sys.exit(1)
"""
    result = subprocess.run([sys.executable, "-c", code, str(memory)], timeout=5)
    assert result.returncode == 0


@pytest.mark.parametrize("kind", ["compile", "dream"])
def test_retry_clock_rollback_allows_recovery_and_rearms_backoff(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace
    from engine.memory import store

    now = 1_800_000_000.0
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: now))
    memory = tmp_path / "memory"
    service = MemoryMaintenanceService
    service._mark_pending(kind, memory)
    store._record_retry_attempt(memory, kind)
    assert service.idle_tick_state(memory) == "deferred"

    now -= 86_400
    assert service.idle_tick_state(memory) == "ready"
    assert service._is_pending(kind, memory)

    # A failed retry uses the corrected clock and must not run every tick.
    store._record_retry_attempt(memory, kind)
    now += store._RETRY_COOLDOWN_SECONDS - 0.25
    assert service.idle_tick_state(memory) == "deferred"
    now += 0.25
    assert service.idle_tick_state(memory) == "ready"


@pytest.mark.parametrize("raw", [b"inf", b"1e999", b"nan", b"unreadable", b"\xff", b"999999999999"])
def test_invalid_retry_marker_does_not_hide_a_due_operation(tmp_path, raw):
    from engine.memory import store

    memory = tmp_path / "memory"
    service = MemoryMaintenanceService
    service.request_compilation(memory)
    service._mark_pending("dream", memory)
    store._record_retry_attempt(memory, "dream")
    marker = memory / ".compile_retry_attempt"
    marker.write_bytes(raw)

    assert service.idle_tick_state(memory) == "mixed"
    assert not store._in_retry_cooldown(memory, "compile")
    assert store._in_retry_cooldown(memory, "dream")
    assert marker.read_bytes() == raw  # a scheduler scan never rewrites state


def test_save_conversation_memory_skips_due_dream_lane_inside_cooldown(
    tmp_path: Path,
) -> None:
    from engine.memory.store import save_conversation_memory

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / ".dream_counter").write_text("50", encoding="utf-8")
    (memory_dir / ".dream_retry_attempt").write_text(str(time.time()), encoding="utf-8")

    maintenance = AsyncMock(return_value=False)
    asyncio.run(save_conversation_memory(
        tmp_path,
        "task",
        "reply",
        had_tools=True,
        dream_maintenance=maintenance,
    ))

    maintenance.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting,eligible", [("compile", "dream"), ("dream", "compile")])
async def test_idle_tick_skips_only_the_cooling_operation(tmp_path, monkeypatch, waiting, eligible):
    from engine.memory.store import _record_retry_attempt

    memory = tmp_path / "memory"
    service = MemoryMaintenanceService(StaticLLM())  # type: ignore[arg-type]
    service._mark_pending(waiting, memory)
    _record_retry_attempt(memory, waiting)
    assert not service.needs_idle_tick(memory)
    service._mark_pending(eligible, memory)
    assert service.needs_idle_tick(memory)
    compile_job, dream_job = AsyncMock(return_value=True), AsyncMock(return_value=True)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", compile_job)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_dream_unlocked", dream_job)

    assert await service.run_idle_maintenance(memory)
    jobs = {"compile": compile_job, "dream": dream_job}
    jobs[eligible].assert_awaited_once()
    jobs[waiting].assert_not_awaited()
    assert service._is_pending(waiting, memory)
    assert not service._is_pending(eligible, memory)
    assert not service.needs_idle_tick(memory)


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_succeeds", [True, False], ids=["completed", "retry"])
async def test_queued_dream_rechecks_pending_after_idle_compile(tmp_path, monkeypatch, idle_succeeds):
    """A turn can make Dream due while an idle tick holds the maintenance lock."""
    from engine.memory.dream import DREAM_INTERVAL

    memory = tmp_path / "memory"
    service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
    service.request_compilation(memory)
    (memory / ".dream_counter").write_text(str(DREAM_INTERVAL - 1), encoding="utf-8")
    compiling, release = asyncio.Event(), asyncio.Event()

    async def compile_batch(self, memory_dir):
        compiling.set()
        await release.wait()
        return True

    dream = AsyncMock(side_effect=[idle_succeeds, True])
    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", compile_batch)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_dream_unlocked", dream)
    idle = asyncio.create_task(service.run_idle_maintenance(memory))
    try:
        await asyncio.wait_for(compiling.wait(), 2)
        assert await asyncio.wait_for(service.record_turn(tmp_path, "turn", "ok", True), 2)
        assert service.maintenance_status(memory)["dream"] == "running"
        dream.assert_not_awaited()
    finally:
        release.set()
        result = await asyncio.wait_for(idle, 3)
        await asyncio.wait_for(service.wait_for_pending_tasks(memory), 3)

    assert result is idle_succeeds
    assert dream.await_count == (1 if idle_succeeds else 2)
    assert service.maintenance_status(memory)["dream"] == "idle"
    assert (memory / ".dream_counter").read_text(encoding="utf-8") == "0"


def test_deferred_schedule_respects_dream_cooldown(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / ".dream_retry_attempt").write_text(str(time.time()), encoding="utf-8")

    service = MemoryMaintenanceService(
        StaticLLM(),
        reviewer=PassReviewer(),
        defer_maintenance=True,
    )
    assert asyncio.run(service._schedule_dream(memory_dir)) is False
    assert not any(
        path == memory_dir.resolve() and kind == "dream"
        for (path, kind) in MemoryMaintenanceService._background_tasks
    )


# ---------------------------------------------------------------------------
# Background-task bookkeeping
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancel_profile_maintenance_keeps_pending_work_and_other_profiles(tmp_path, monkeypatch):
    profile = tmp_path / "agent"
    compile_dir = profile / "projects" / ("a" * 64) / "memory"
    dream_dir = profile / "projects" / ("b" * 64) / "memory"
    other = tmp_path / "agent-other" / "projects" / ("a" * 64) / "memory"
    started = {path: asyncio.Event() for path in (compile_dir, dream_dir, other)}
    release = asyncio.Event()

    async def maintain(self, memory_dir):
        started[memory_dir].set()
        await release.wait()
        return True

    service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", maintain)
    monkeypatch.setattr(MemoryMaintenanceService, "_run_dream_unlocked", maintain)
    try:
        await service._schedule_compilation(compile_dir)
        await service._schedule_dream(dream_dir)
        await service._schedule_compilation(other)
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started.values())), 2)
        await asyncio.wait_for(service.cancel_background_tasks(profile), 2)
        assert service.maintenance_status(compile_dir)["compile"] == "pending"
        assert service.maintenance_status(dream_dir)["dream"] == "pending"
        assert service.maintenance_status(other)["compile"] == "running"
    finally:
        release.set()
        for path in started:
            await service.wait_for_pending_tasks(path)

    for path in (compile_dir, dream_dir):
        assert service.needs_idle_tick(path)
        assert await service.run_idle_maintenance(path)
        assert not service.needs_idle_tick(path)
    assert service.maintenance_status(other)["compile"] == "idle"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX daemon lock")
@pytest.mark.parametrize("change", ["moved", "replaced", "link", "marker"])
async def test_idle_store_changes_while_waiting_for_maintenance_lock(tmp_path, monkeypatch, change):
    from engine.memory import _files

    memory = tmp_path / "agent" / "projects" / ("a" * 64) / "memory"
    original, other = tmp_path / "original", tmp_path / "other"
    service = MemoryMaintenanceService(StaticLLM())
    service.request_compilation(memory)
    service.request_compilation(other)
    compile_batch = AsyncMock(return_value=True)
    monkeypatch.setattr(MemoryMaintenanceService, "_compile_batch", compile_batch)
    waiting = asyncio.Event()
    loop = asyncio.get_running_loop()
    acquire = _files._acquire_lock_handle

    def observe(*args, **kwargs):
        try:
            return acquire(*args, **kwargs)
        except BlockingIOError:
            loop.call_soon_threadsafe(waiting.set)
            raise

    with _files.interprocess_file_lock(memory / ".maintenance"):
        monkeypatch.setattr(_files, "_acquire_lock_handle", observe)
        job = asyncio.create_task(service.run_idle_maintenance(memory))
        await asyncio.wait_for(waiting.wait(), 3)
        if change == "marker":
            (memory / ".compile_retry_attempt").symlink_to(other / "marker")
        else:
            memory.rename(original)
            if change == "replaced":
                service.request_compilation(memory)
            elif change == "link":
                memory.symlink_to(other, target_is_directory=True)

    with pytest.raises((OSError, ValueError)):
        await asyncio.wait_for(job, 3)
    compile_batch.assert_not_awaited()
    assert not (other / ".maintenance.lock").exists()
    if change == "moved":
        assert not memory.exists()
    if change == "replaced":
        assert not (memory / ".maintenance.lock").exists()
        assert service.needs_idle_tick(memory)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX daemon lock")
async def test_shutdown_cancels_unacquired_maintenance_lock(tmp_path, monkeypatch):
    from engine.memory import _files

    profile = tmp_path / "agent"
    memory = profile / "projects" / ("a" * 64) / "memory"
    service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
    attempted = asyncio.Event()
    acquire = _files._acquire_lock_handle
    loop = asyncio.get_running_loop()

    def observe(*args, **kwargs):
        loop.call_soon_threadsafe(attempted.set)
        return acquire(*args, **kwargs)

    with _files.interprocess_file_lock(memory / ".maintenance"):
        monkeypatch.setattr(_files, "_acquire_lock_handle", observe)
        await service._schedule_compilation(memory)
        await asyncio.wait_for(attempted.wait(), 2)
        stop = asyncio.create_task(service.cancel_background_tasks(profile))
        done, _ = await asyncio.wait({stop}, timeout=1)
    await asyncio.wait_for(stop, 2)
    assert done, "shutdown waited for an unrelated process to release its lock"
    assert service.needs_idle_tick(memory)
    assert await service.run_idle_maintenance(memory)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["compile", "dream", "lock"])
async def test_repeated_cancellation_waits_for_memory_file_workers(tmp_path, monkeypatch, operation):
    import threading
    from engine.memory import _files

    memory = tmp_path / "memory"
    service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    completed = []

    def block(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        completed.append(operation)

    if operation == "lock":
        # Interrupt acquisition after the thread has opened the lock. The
        # coroutine must release that file descriptor before propagating cancel.
        acquire = _files._acquire_lock_handle
        handles = []

        def slow_acquire(target, **kwargs):
            handles.append(acquire(target, **kwargs))
            block()
            return handles[-1]

        monkeypatch.setattr(_files, "_acquire_lock_handle", slow_acquire)
    elif operation == "compile":
        monkeypatch.setattr("engine.memory.compile.ensure_durable_template", block)
    else:
        monkeypatch.setattr("engine.memory.dream._cleanup_log", block)

    kind = "dream" if operation == "dream" else "compile"
    if kind == "dream":
        await service._schedule_dream(memory)
    else:
        await service._schedule_compilation(memory)
    task = service._background_tasks[memory.resolve(), kind]
    try:
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(2):
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.05)
            assert not done, "memory operation released its lock before file work finished"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert completed == [operation]
    if operation == "lock":
        assert handles[0].closed
    assert service.needs_idle_tick(memory)


@pytest.mark.asyncio
async def test_background_task_finish_does_not_evict_a_new_registration(
    tmp_path: Path,
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    key = (memory_dir.resolve(), "compile")

    async def quick() -> None:
        return None

    old_task = asyncio.create_task(quick())
    await old_task
    new_task = asyncio.create_task(asyncio.Event().wait())
    MemoryMaintenanceService._background_tasks[key] = new_task

    MemoryMaintenanceService._discard_completed_task(key, old_task)

    assert MemoryMaintenanceService._background_tasks.get(key) is new_task
    new_task.cancel()
    try:
        await new_task
    except asyncio.CancelledError:
        pass
    MemoryMaintenanceService._background_tasks.pop(key, None)


@pytest.mark.asyncio
async def test_background_task_finish_pops_only_the_registered_completed_task(
    tmp_path: Path,
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    key = (memory_dir.resolve(), "dream")

    async def quick() -> None:
        return None

    task = asyncio.create_task(quick())
    await task
    MemoryMaintenanceService._background_tasks[key] = task

    MemoryMaintenanceService._discard_completed_task(key, task)

    assert key not in MemoryMaintenanceService._background_tasks


# ---------------------------------------------------------------------------
# Audit-history retention
# ---------------------------------------------------------------------------

def test_trim_memory_history_keeps_recent_entries(tmp_path: Path) -> None:
    from engine.memory.history import trim_memory_history

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    history_path = memory_dir / "memory_history.jsonl"
    stale = json.dumps({
        "timestamp": "2020-01-01T00:00:00+00:00",
        "target": "durable",
        "status": "written",
    })
    recent = json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "target": "durable",
        "status": "written",
    })
    history_path.write_text(stale + "\n" + recent + "\n", encoding="utf-8")

    assert trim_memory_history(memory_dir) is True
    remaining = history_path.read_text(encoding="utf-8").splitlines()
    assert len(remaining) == 1
    assert "2020-01-01" not in remaining[0]


def test_trim_memory_history_caps_entry_count(tmp_path: Path) -> None:
    from engine.memory.history import trim_memory_history

    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    now = datetime.now(timezone.utc)
    lines = [
        json.dumps({
            "timestamp": (now - timedelta(minutes=index)).isoformat(),
            "target": "dream",
            "status": "written",
        })
        for index in range(60)
    ]
    (memory_dir / "memory_history.jsonl").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )

    assert trim_memory_history(memory_dir, max_entries=10) is True
    remaining = (memory_dir / "memory_history.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(remaining) == 10


def test_dream_maintenance_trims_stale_audit_history(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    stale = json.dumps({
        "timestamp": "2020-01-01T00:00:00+00:00",
        "target": "dream",
        "status": "written",
    })
    (memory_dir / "memory_history.jsonl").write_text(stale + "\n", encoding="utf-8")
    original = _DREAM_DOC.format(
        detail="Keep the original storage decision for this project with enough detail."
    )
    replacement = _DREAM_DOC.format(
        detail="Use the corrected storage decision for this project with enough detail."
    )
    (memory_dir / "durable.md").write_text(original, encoding="utf-8")
    (memory_dir / "recent.jsonl").write_text(
        json.dumps({
            "task": "storage correction",
            "summary": "Use the corrected storage decision for this project.",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kind": "decision",
            "scope": "project",
            "evidence": "user_explicit",
        }) + "\n",
        encoding="utf-8",
    )

    result = asyncio.run(
        MemoryMaintenanceService(
            StaticLLM(replacement),
            reviewer=PassReviewer(),
        ).run_dream(memory_dir)
    )

    assert result is True
    remaining = (memory_dir / "memory_history.jsonl").read_text(
        encoding="utf-8"
    ).splitlines()
    assert remaining
    assert all("2020-01-01" not in line for line in remaining)


def test_record_turn_does_not_queue_behind_a_running_compile(tmp_path: Path) -> None:
    """A turn's evidence write must not wait out a multi-minute compile.

    Regression: record_turn took the same _operation_lock a background compile
    holds for the length of its LLM review rounds.  The turn then blew the 30s
    lifecycle/hook timeout and the user was told "本轮记忆保存失败" for a write
    that was never actually attempted.
    """
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)

    async def run() -> bool:
        service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
        # Stand in for a compile that is mid-flight and holding the lock.
        async with MemoryMaintenanceService._operation_lock(memory_dir):
            return await asyncio.wait_for(
                service.record_turn(
                    tmp_path,
                    "what changed",
                    "verified reply",
                    had_tools=True,
                ),
                timeout=5,
            )

    assert asyncio.run(run()) is True
    assert (memory_dir / "recent.jsonl").is_file(), "evidence must reach the log"


def test_dream_and_evidence_writes_stay_mutually_exclusive(tmp_path: Path) -> None:
    """Splitting the lock must not let an append race Dream's log rewrite."""
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)

    async def run() -> None:
        service = MemoryMaintenanceService(StaticLLM(), defer_maintenance=True)
        async with MemoryMaintenanceService._evidence_lock(memory_dir):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    service.record_turn(
                        tmp_path,
                        "what changed",
                        "verified reply",
                        had_tools=True,
                    ),
                    timeout=1,
                )

    asyncio.run(run())
