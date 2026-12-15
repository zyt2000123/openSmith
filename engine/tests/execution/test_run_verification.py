"""Resume cards need a fresh sandbox result, never a model's claim or echoed text."""

from __future__ import annotations

import json

import pytest

from engine.execution import EventType, ExecutionEvent, RunStateStore
from engine.execution.orchestration.run_state import project_execution_event
from engine.sandbox import CommandResult
from engine.tool.interface import ToolCall
from engine.tool.registry import ToolRegistry
from engine.tool.verification import command_evidence


@pytest.mark.parametrize(
    "command,runner",
    [
        ("pytest -q tests/test_ui.py", "pytest"),
        ("python3 -m pytest -q", "pytest"),
        ("uv run python -m pytest", "pytest"),
        ("npm test", "npm test"),
        ("pnpm run test", "pnpm test"),
        ("node --test dist/example.test.js", "node --test"),
        ("echo pytest", None),
        ("pytest --help", None),
        ("pytest --collect-only", None),
        ("pytest; true", None),
        ("npm test || true", None),
        ("npm test\ntrue", None),
        ("npm test --if-present", None),
        ("pytest $(echo tests)", None),
        ("npm test -- --listTests", None),
    ],
)
def test_only_single_test_commands_have_evidence(command, runner):
    result = command_evidence(command, CommandResult(exit_code=0))
    assert (result or {}).get("runner") == runner


def test_no_verified_exit_code_without_a_complete_command():
    for result in (
        None,
        CommandResult(None),
        CommandResult(0, timed_out=True),
        CommandResult(0, error="error"),
        CommandResult(0, output_incomplete=True),
    ):
        assert command_evidence("pytest", result) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("code,approved", [(0, True), (1, False), (0, False)])
async def test_real_result_survives_approval_restart_and_is_invalidated_by_a_write(
    tmp_path, code, approved
):
    class Sandbox:
        name = "sandbox"
        last_result = CommandResult(0)

        async def run_command(self, command, **kwargs):
            self.last_result = CommandResult(code, stdout="private output")
            return self.last_result

    async def shell(command, environment=None):
        if command != "npm test":
            await environment.run_command(command)
        return f"[exit_code={code}]\nprivate output"

    registry = ToolRegistry()
    registry.register(
        "shell",
        "test fixture",
        {"type": "object"},
        shell,
        execution_environment="sandbox",
        opaque_command=True,
        side_effect="external",
    )
    registry.bind_execution_environment(Sandbox())
    stale = await registry.execute(
        ToolCall(id="stale", name="shell", arguments={"command": "npm test"})
    )
    assert not stale.metadata.get("test_result")
    result = await registry.execute(
        ToolCall(id="fresh", name="shell", arguments={"command": "pytest -q"})
    )
    assert result.metadata["test_result"] == {"runner": "pytest", "exit_code": code}
    store = RunStateStore(tmp_path)
    store.create("run", agent_id="agent", working_dir=str(tmp_path))
    store.transition("run", "running")
    event = {
        "id": "fresh",
        "name": "shell",
        "metadata": result.metadata,
        "error": bool(code),
        "result_hash": "a" * 64,
        "side_effect_status": "completed" if not code else "unknown",
    }
    if approved:
        store.request_approval(
            "run", approval_id="a", tool_name="shell", level="execute", reason="test"
        )
        store.resolve_approval("run", "a", approved=True)
        event.update(approval_id="a", approval_outcome="granted")
    project_execution_event(
        store, "run", ExecutionEvent(EventType.TOOL_CALL_RESULT, event)
    )
    persisted = RunStateStore(tmp_path).get("run")
    assert persisted.test_result == {
        "runner": "pytest",
        "exit_code": code,
        "result_hash": "a" * 64,
    }
    assert "private output" not in json.dumps(persisted.to_dict())
    project_execution_event(
        store,
        "run",
        ExecutionEvent(
            EventType.TOOL_CALL_RESULT,
            {
                "id": "next",
                "name": "write_file",
                "side_effect_status": "completed",
            },
        ),
    )
    assert store.get("run").test_result is None
