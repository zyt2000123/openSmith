"""Offline acceptance tests across the application, engine, disk, and database."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.infrastructure.auth import get_local_token
from app.infrastructure.database import get_app_db
from app.infrastructure.repositories.agent_profile_repo import AgentProfileRepo
from app.infrastructure.repositories.session_repo import SessionRepo
from app.main import app
from app.services.engine_runtime import build_engine_runtime
from app.services.session_service import SessionService
from common import config
from common.database import close_db
from engine.execution import EngineRequest, RunStateStore, RunStatus, reply_with_runtime
from engine.llm.contracts import ChatResponse, LLMResponseError
from engine.llm.model_config import LLMUsage, resolve_llm_config
from engine.tool.interface import ToolCall
from engine.tool.registry import ToolRegistry
from engine.tool.snapshot import use_snapshot_context


class OfflineModel:
    provider = "openai"
    model = "local-fake"
    rate_limited = False

    async def chat(self, messages, *args, **kwargs):
        self.prompt = messages[0]["content"]
        if self.rate_limited:
            raise LLMResponseError("LLM request failed (HTTP 429)")
        return ChatResponse(text="replacement answer")

    async def close(self):
        pass

    def get_for_config(self, configured, *, usage):
        return self


@dataclass
class Case:
    client: AsyncClient
    sid: str
    agent: str
    store: RunStateStore
    messages: SessionRepo
    svc: SessionService
    model: OfflineModel
    root: Path

    async def partial_run(self, notes: int = 0, run_id: str | None = None) -> str:
        first = await self.messages.add_message(
            self.sid, "user", "Summarize the change"
        )
        run_id = run_id or uuid4().hex
        self.store.create(
            run_id,
            agent_id=self.agent,
            session_id=self.sid,
            message_id=first["id"],
            identity_id="smith",
            working_dir=str(self.root),
        )
        self.store.transition(run_id, RunStatus.RUNNING)
        self.store.transition(run_id, RunStatus.INCOMPLETE, reason="interrupted")
        for index in range(notes):
            await self.messages.add_message(
                self.sid,
                "user",
                f"note {index}",
                kind="steering",
                parent_message_id=first["id"],
            )
        await self.messages.add_message(self.sid, "assistant", "useful partial")
        return run_id

    async def answers(self) -> list[str]:
        rows = await self.messages.get_messages(self.sid)
        return [row["content"] for row in rows if row["role"] == "assistant"]


@pytest_asyncio.fixture(autouse=True)
async def isolated(tmp_path, monkeypatch):
    paths = config.PATHS
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "AGENT_SMITH_RECORD_LLM",
        "AGENT_SMITH_E2E",
        "AGENT_SMITH_PROJECT_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "MODEL": "env-demo",
        "PROVIDER": "openai",
        "API_KEY": "test-placeholder-only",
        "BASE_URL": "https://model.test/v1",
    }.items():
        monkeypatch.setenv("AGENTSMITH_LLM_" + name, value)
    try:
        yield paths
    finally:
        await close_db()


@pytest_asyncio.fixture
async def client(isolated):
    headers = {"Authorization": "Bearer " + get_local_token()}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as http:
        yield http


@pytest_asyncio.fixture
async def case(client, isolated, tmp_path, monkeypatch):
    response = await client.post(
        "/api/agent/sessions", json={"title": "Iteration check"}
    )
    assert response.status_code == 201
    sid = response.json()["id"]
    agent = response.json()["agent_id"]
    repo = SessionRepo()
    store = RunStateStore(isolated.agent_dir)
    svc = SessionService(repo, AgentProfileRepo(), run_state_store=store)
    model = OfflineModel()

    async def local_runtime(*args):
        return build_engine_runtime(
            agent, "Smith", session_id=sid, llm_client_manager=model
        )

    monkeypatch.setattr(svc, "_build_runtime", local_runtime)
    project = tmp_path / "project"
    project.mkdir()
    return Case(client, sid, agent, store, repo, svc, model, project)


async def terminal(stream):
    events = [event async for event in stream]
    assert events[-1]["event"] == "done"
    return json.loads(events[-1]["data"])


@pytest.mark.asyncio
@pytest.mark.parametrize("existed,manual", [(True, False), (True, True), (False, True)])
async def test_undo_respects_later_edits(case, existed, manual):
    path = case.root / "notes.md"
    if existed:
        path.write_text("original")
    registry = ToolRegistry()

    async def write_note(path: str, content: str) -> str:
        target = Path(path)
        assert target.resolve().parent == case.root.resolve()
        target.write_text(content)
        return "ok"

    registry.register(
        "write_file",
        "Write a disposable note",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        write_note,
        is_write_tool=True,
        side_effect="write",
        path_args=("path",),
    )
    with use_snapshot_context(case.sid, "demo"):
        result = await registry.execute(
            ToolCall(
                id="demo-write",
                name="write_file",
                arguments={"path": str(path), "content": "from Smith"},
            )
        )
    assert not result.is_error and path.read_text() == "from Smith"
    if manual:
        path.write_text("my later revision")
    response = await case.client.post(f"/api/agent/sessions/{case.sid}/rewind", json={})
    assert response.status_code == 200
    if manual:
        assert response.json()["conflict_files"] == [str(path.resolve())]
    assert path.exists() and path.read_text() == (
        "my later revision" if manual else "original"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "rate_limit", "database_failure"])
async def test_resume_preserves_useful_content_on_failure(case, mode):
    run_id = await case.partial_run()
    case.model.rate_limited = mode == "rate_limit"
    if mode == "database_failure":
        db = await get_app_db()
        # Both replacement strategies must survive a rollback.
        for action in ("INSERT", "UPDATE"):
            await db.execute(f"""
                CREATE TRIGGER fail_replacement_{action} BEFORE {action} ON messages
                WHEN NEW.role='assistant' AND NEW.content='replacement answer'
                BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END
            """)
        await db.commit()
    result = await terminal(await case.svc.prepare_resume_run(case.agent, run_id))
    if mode == "success":
        assert result["status"] == "completed"
        assert await case.answers() == ["replacement answer"]
    else:
        assert result["status"] == "failed"
        assert await case.answers() == ["useful partial"]
        assert result["reply_replaced"] is False
        assert case.store.get(run_id).status == RunStatus.FAILED
        if mode == "database_failure":
            assert result["reason"] == "reply_persistence_failed"
            for action in ("INSERT", "UPDATE"):
                await db.execute(f"DROP TRIGGER fail_replacement_{action}")
            await db.commit()
        case.model.rate_limited = False
        (record,) = (
            await case.client.get(
                "/api/agent/continuity", params={"working_dir": str(case.root)}
            )
        ).json()
        assert record["resumable"]
        retry = await terminal(await case.svc.prepare_resume_run(case.agent, run_id))
        assert retry["status"] == "completed" and retry["reply_replaced"]
        assert await case.answers() == ["replacement answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("notes", [18, 19, 20])
async def test_new_user_turn_always_prevents_old_resume(case, notes):
    run_id = await case.partial_run(notes)
    await case.messages.add_message(case.sid, "user", "a newer turn")
    try:
        stream = await case.svc.prepare_resume_run(case.agent, run_id)
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        await stream.aclose()
        pytest.fail("A newer ordinary turn was overlooked")


@pytest.mark.asyncio
async def test_environment_only_boot(client):
    engine = resolve_llm_config(usage=LLMUsage.INTERACTIVE)
    assert all(engine.get(k) for k in ("api_key", "model", "base_url"))
    response = await client.get("/api/config/llm")
    assert response.status_code == 200
    assert "test-placeholder-only" not in response.text
    assert response.json()["configured"] is True
    assert response.json()["effective"]["model"] == "env-demo"
    assert response.json()["effective"]["sources"]["api_key"] == "environment"
    for path in config.PATHS.data_dir.rglob("*.yaml"):
        assert "test-placeholder-only" not in path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["解释事件循环", "TDD 是什么？"])
async def test_explicit_teaching_stays_available(case, question):
    stream = await case.svc.prepare_stream_message(
        case.agent, case.sid, question, skill_name="teach", working_dir=str(case.root)
    )
    result = await terminal(stream)
    assert result["status"] == "completed", await case.answers()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question,expected",
    [
        ("请用 TDD 开发登录模块", "tdd-development"),
        ("TDD 是什么？", None),
        ("不要做代码评审，帮我解释这段话", None),
        ("请帮我审阅这篇文章", None),
    ],
)
async def test_trigger_requires_action_intent(case, question, expected):
    runtime, services = build_engine_runtime(
        case.agent, "Smith", session_id=case.sid, llm_client_manager=case.model
    )
    try:
        assert runtime.identity_catalog.resolve(question).pipeline_id == expected
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_unassigned_legacy_project_memory_is_not_assumed_to_belong_to_b(
    case, isolated
):
    # An old, unassigned durable view must stay on disk but out of new projects.
    memory = isolated.agent_dir / "memory"
    memory.mkdir(exist_ok=True)
    (memory / "durable.md").write_text(
        "# Durable Project Memory\n\n## Verified Outcomes\n- ALPHA_ONLY uses pnpm.\n"
    )
    (isolated.agent_dir / "context.md").write_text(
        "# Smith Context\n\n## Confirmed Preferences\n- SHARED_PREF brief answers.\n"
    )
    b = case.root / "beta"
    (b / ".smith").mkdir(parents=True)
    (b / ".smith/SMITH.md").write_text("RULE_BETA")
    runtime, services = build_engine_runtime(
        case.agent, "Smith", session_id=case.sid, llm_client_manager=case.model
    )
    try:
        await reply_with_runtime(
            EngineRequest(
                message="Which package manager?", working_dir=str(b), ephemeral=True
            ),
            runtime,
            services,
        )
        assert "RULE_BETA" in case.model.prompt and "SHARED_PREF" in case.model.prompt
        leaked = "ALPHA_ONLY" in case.model.prompt
        assert not leaked, "Unassigned project A memory appeared in the prompt for B"
    finally:
        await services.close()

    assert "ALPHA_ONLY" in (memory / "durable.md").read_text()


@pytest.mark.asyncio
async def test_recovery_is_project_local_and_checks_for_newer_turns(case):
    (case.root / ".git").mkdir()
    subdir = case.root / "src"
    subdir.mkdir()
    other = case.root.parent / "other"
    other.mkdir()
    run_id = await case.partial_run()
    url = "/api/agent/continuity"
    response = await case.client.get(url, params={"working_dir": str(subdir)})
    assert response.status_code == 200
    (item,) = response.json()
    assert item["run_id"] == run_id
    assert item["resumable"] is True
    assert item["verification"] == "unknown"
    assert (await case.client.get(url, params={"working_dir": str(other)})).json() == []
    short = await case.client.get(f"/api/agent/runs/{run_id[:10]}")
    assert short.json()["run_id"] == run_id
    await case.messages.add_message(case.sid, "user", "a newer turn")
    current = await case.client.get(url, params={"working_dir": str(case.root)})
    assert current.json()[0]["resumable"] is False
    assert "newer" in current.json()[0]["resume_blocked"].lower()


@pytest.mark.asyncio
async def test_overlapping_run_prefix_is_ambiguous(case):
    for suffix in ("1", "2"):
        await case.partial_run(run_id="cafebabeee" + suffix * 22)
    response = await case.client.get("/api/agent/runs/cafebabeee")
    assert response.status_code == 409
    assert "ambiguous" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_preview_masks_credentials_and_refuses_stale_consent(case):
    from engine.tool.snapshot import get_snapshot

    snap = get_snapshot(case.sid)
    path = case.root / "notes.txt"
    path.write_text("old\n")
    snap.track(str(path), run_id="ab123456789")
    path.write_text("Bearer sk-example-private-value-123456789\n")
    snap.record_written(str(path), run_id="ab123456789")
    base = f"/api/agent/sessions/{case.sid}/rewind"
    preview = await case.client.get(base + "/preview", params={"run_id": "ab12345678"})
    assert preview.status_code == 200 and "example-private-value" not in preview.text
    assert "+old" in preview.json()["files"][0]["diff"]
    path.write_text("later")
    result = await case.client.post(
        base,
        json={
            "run_id": preview.json()["run_id"],
            "preview_token": preview.json()["preview_token"],
        },
    )
    assert result.json()["reason"] == "preview_changed"
    assert path.read_text() == "later"


@pytest.mark.asyncio
async def test_disconnect_before_resume_completion_keeps_saved_reply(case):
    run_id = await case.partial_run()
    stream = await case.svc.prepare_resume_run(case.agent, run_id)
    async for event in stream:
        if event["event"] == "message":
            break
    else:
        pytest.fail("The model did not stream an answer")
    await stream.aclose()
    assert await case.answers() == ["useful partial"]


@pytest.mark.asyncio
async def test_newer_turn_while_resuming_prevents_commit(case):
    run_id = await case.partial_run()
    stream = await case.svc.prepare_resume_run(case.agent, run_id)
    async for event in stream:
        if event["event"] == "message":
            await case.messages.add_message(case.sid, "user", "newer request")
            break
    done = await terminal(stream)
    assert done["status"] == "failed"
    assert await case.answers() == ["useful partial"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,disabled,identity,reason",
    [
        ("teach", True, "smith", "disabled"),
        ("grill-me", True, "smith", "disabled"),
        ("teach", False, "coding", "not allowed"),
        ("no-such-toolkit", False, "smith", "not installed"),
    ],
)
async def test_explain_unavailable_explicit_skill(
    case, isolated, name, disabled, identity, reason
):
    from engine.skill.settings import set_skill_enabled

    if disabled:
        set_skill_enabled(isolated.agent_dir, name, enabled=False)
    stream = await case.svc.prepare_stream_message(
        case.agent,
        case.sid,
        "TDD",
        skill_name=name,
        identity_id=identity,
        working_dir=str(case.root),
    )
    done = await terminal(stream)
    assert done["status"] == "incomplete"
    assert reason in (await case.answers())[-1].lower()


@pytest.mark.asyncio
async def test_config_source_precedence_and_missing_fields(
    client, isolated, monkeypatch
):
    from common.yaml_utils import save_yaml

    monkeypatch.delenv("AGENTSMITH_LLM_API_KEY")
    partial = (await client.get("/api/config/llm")).json()
    assert not partial["configured"]
    assert partial["effective"]["missing"] == ["api_key"]
    assert partial["effective"]["connectivity"] == "unchecked"
    save_yaml(
        isolated.data_dir / "config.yaml",
        {"llm": {"api_key": "file-key", "model": "base"}},
    )
    save_yaml(
        isolated.agent_dir / "config.yaml",
        {
            "llm": {
                "routes": {
                    "interactive": {"model": "runtime-route", "api_key": "route-key"}
                }
            }
        },
    )
    response = await client.get("/api/config/llm")
    assert "route-key" not in response.text and "file-key" not in response.text
    public = response.json()
    assert public["model"] == "base"
    assert public["configured"]
    assert public["effective"]["sources"]["api_key"] == "runtime.routes.interactive"
    assert (
        public["effective"]["model"] == resolve_llm_config()["model"] == "runtime-route"
    )
    saved = await client.post("/api/config/llm", json={"vendor": "Private relay"})
    assert saved.status_code == 200
    assert "route-key" not in (isolated.data_dir / "config.yaml").read_text()


@pytest.mark.asyncio
async def test_doctor_checks_effective_settings_without_a_model_request(case, isolated):
    from engine.sandbox.doctor import run_doctor_async

    report = await run_doctor_async(
        cwd=case.root, data_dir=isolated.data_dir, run_probes=False, check_llm=True
    )
    check = next(item for item in report.checks if item.id == "llm.config")
    assert check.status == "pass"
    assert "environment" in check.summary
    assert "test-placeholder-only" not in str(report.to_dict())


@pytest.mark.asyncio
async def test_restart_and_compilation_scope_follow_the_git_project(case, isolated):
    from engine.memory.projects import project_memory_dir

    profile = isolated.agent_dir
    (profile / "context.md").write_text(
        "# Smith Context\n\n## Confirmed Preferences\n- SHARED_LANGUAGE\n"
    )
    roots = [case.root / name for name in ("alpha", "beta")]
    for directory, marker in zip(roots, ("ALPHA_PNPM", "BETA_NPM")):
        (directory / ".git").mkdir(parents=True)
        (directory / "src").mkdir()
        memory = project_memory_dir(profile, directory)
        memory.mkdir(parents=True)
        (memory / "durable.md").write_text(
            f"# Durable Project Memory\n\n## Verified Outcomes\n- {marker}\n"
        )
    for directory, expected, absent in (
        (roots[0], "ALPHA_PNPM", "BETA_NPM"),
        (roots[1], "BETA_NPM", "ALPHA_PNPM"),
        (roots[0] / "src", "ALPHA_PNPM", "BETA_NPM"),
    ):
        runtime, services = build_engine_runtime(
            case.agent, "Smith", session_id=case.sid, llm_client_manager=case.model
        )
        try:
            await reply_with_runtime(
                EngineRequest(
                    message="package manager?",
                    working_dir=str(directory),
                    ephemeral=True,
                ),
                runtime,
                services,
            )
            assert "SHARED_LANGUAGE" in case.model.prompt
            assert expected in case.model.prompt and absent not in case.model.prompt
        finally:
            await services.close()


@pytest.mark.asyncio
async def test_idle_tick_only_retries_scoped_stores(case, isolated, monkeypatch):
    from app.services import scheduler
    from engine.memory.maintenance import MemoryMaintenanceService
    from engine.memory.projects import project_memory_dir

    profile = isolated.agent_dir
    legacy = profile / "memory"
    MemoryMaintenanceService.request_compilation(legacy)
    roots = [case.root / name for name in ("A", "B", "C")]
    for root in roots:
        root.mkdir()
    stores = [project_memory_dir(profile, root) for root in roots]
    for store in stores[:2]:
        MemoryMaintenanceService.request_compilation(store)
    status = "/api/agent/memory/status"
    for root, expected in zip(roots, ("pending", "pending", "idle")):
        result = await case.client.get(status, params={"working_dir": str(root)})
        assert result.json()["compile"] == expected
    assert not stores[2].exists()
    assert (await case.client.get(status)).json()["compile"] == "idle"
    assert (
        await case.client.get(
            status, params={"working_dir": str(case.root / "missing")}
        )
    ).status_code == 422
    visited = []

    async def tick(memory, services):
        visited.append(memory)
        if len(visited) == 1:
            raise RuntimeError("one project failed")
        return True

    monkeypatch.setattr(scheduler, "run_memory_idle_tick", tick)
    monkeypatch.setattr(scheduler, "build_memory_maintenance_services", OfflineModel)
    assert not await scheduler.run_memory_maintenance_tick()
    assert set(visited) == set(stores[:2])


@pytest.mark.asyncio
async def test_discovery_does_not_run_tools_and_resume_is_bound_to_project_and_session(
    case, isolated
):
    (case.root / ".git").mkdir()
    run_id = await case.partial_run()
    other = case.root.parent / "other"
    other.mkdir()
    original = case.store.get(run_id).to_dict()
    snapshots = isolated.data_dir / "snapshots" / case.sid
    assert not snapshots.exists()
    found = await case.client.get(
        "/api/agent/continuity", params={"working_dir": str(case.root)}
    )
    assert found.json()[0]["title"] == "Summarize the change"
    assert found.json()[0]["file_count"] == 0
    assert not snapshots.exists()
    assert not hasattr(case.model, "prompt")
    assert case.store.get(run_id).to_dict() == original
    route = f"/api/agent/runs/{run_id[:10]}"
    for url in (route, f"{route}/changes"):
        assert (
            await case.client.get(url, params={"working_dir": str(other)})
        ).status_code == 409
    for cwd, session in [(case.root, "other-session"), (other, case.sid)]:
        rejected = await case.client.post(
            f"{route}/resume", json={"working_dir": str(cwd), "session_id": session}
        )
        assert rejected.status_code == 409
    assert case.store.get(run_id).to_dict() == original
    assert await case.answers() == ["useful partial"]
    assert (
        await case.client.get(
            "/api/agent/continuity",
            params={"working_dir": str(case.root), "session_id": "other-session"},
        )
    ).json() == []
    missing = await case.client.get(
        "/api/agent/runs/deadbeef00", params={"working_dir": str(case.root)}
    )
    assert missing.status_code == 404
    assert "expired" in missing.json()["detail"].lower()


@pytest.mark.asyncio
async def test_discovery_reports_structured_results_and_unverified_followup_edits(case):
    from engine.tool.snapshot import get_snapshot

    run_id = await case.partial_run()
    path = case.root / "notice.md"
    path.write_text("before\n")
    snapshot = get_snapshot(case.sid)
    snapshot.track(str(path), run_id=run_id)
    path.write_text("from Smith\n")
    snapshot.record_written(str(path), run_id=run_id)
    query = {"working_dir": str(case.root)}
    url = "/api/agent/continuity"
    for code, expected in [(0, "passed"), (1, "failed")]:
        state = case.store.get(run_id)
        state.test_result = {
            "runner": "pytest",
            "exit_code": code,
            "result_hash": "a" * 64,
        }
        case.store.save(state)
        (record,) = (await case.client.get(url, params=query)).json()
        assert record["file_count"] == 1 and record["conflict_count"] == 0
        assert record["verification"] == expected
        assert record["test_runner"] == "pytest"
    changes = await case.client.get(
        f"/api/agent/runs/{run_id[:10]}/changes", params=query
    )
    assert changes.status_code == 200
    assert "preview_token" not in changes.text
    assert "+from Smith" in changes.json()["files"][0]["diff"]
    assert path.read_text() == "from Smith\n"
    path.write_text("manual changes")
    (record,) = (await case.client.get(url, params=query)).json()
    assert record["conflict_count"] == 1 and record["edited_count"] == 1
    assert record["verification"] == "unknown"
    assert path.read_text() == "manual changes"


@pytest.mark.asyncio
async def test_moved_launch_directory_cannot_retarget_recovery(case):
    repo = case.root
    (repo / ".git").mkdir()
    case.root = repo / "src"
    case.root.mkdir()
    run_id = await case.partial_run()
    case.root.rename(repo / "renamed")
    case.root.symlink_to(repo / "renamed", target_is_directory=True)
    (row,) = (
        await case.client.get(
            "/api/agent/continuity", params={"working_dir": str(repo)}
        )
    ).json()
    assert not row["resumable"]
    assert "directory" in row["resume_blocked"].lower()
    with pytest.raises(HTTPException, match="directory"):
        await case.svc.prepare_resume_run(case.agent, run_id)
    assert await case.answers() == ["useful partial"]


@pytest.mark.asyncio
async def test_bare_lookup_shows_completed_without_reopening_and_scopes_prefix_to_owner(
    case,
):
    rid = await case.partial_run()
    case.store.resume(rid)
    case.store.transition(rid, RunStatus.COMPLETED)
    case.store.create(
        rid[:10] + "0" * 22,
        agent_id="another",
        session_id=case.sid,
        working_dir=str(case.root),
    )
    query = {"working_dir": str(case.root)}
    (row,) = (await case.client.get("/api/agent/continuity", params=query)).json()
    assert row["run_id"] == rid and not row["resumable"]
    assert "completed" in row["resume_blocked"]
    assert (await case.client.get(f"/api/agent/runs/{rid[:10]}")).json()[
        "run_id"
    ] == rid
    restored = await case.client.post(
        f"/api/agent/runs/{rid[:10]}/resume", json={**query, "session_id": case.sid}
    )
    assert restored.status_code == 409
    assert await case.answers() == ["useful partial"]


@pytest.mark.asyncio
async def test_cancelled_delivery_stays_resumable_without_losing_the_reply(
    case, monkeypatch
):
    import asyncio

    run_id = await case.partial_run()

    async def cancel(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(case.messages, "replace_interrupted_reply", cancel)
    with pytest.raises(asyncio.CancelledError):
        await terminal(await case.svc.prepare_resume_run(case.agent, run_id))
    assert await case.answers() == ["useful partial"]
    assert case.store.get(run_id).status == RunStatus.CANCELLED
    (record,) = (
        await case.client.get(
            "/api/agent/continuity", params={"working_dir": str(case.root)}
        )
    ).json()
    assert record["resumable"]


@pytest.mark.asyncio
async def test_rewind_clears_verification_only_after_files_change(case):
    from engine.tool.snapshot import get_snapshot

    rid = await case.partial_run()
    path = case.root / "verified.txt"
    snapshot = get_snapshot(case.sid)
    snapshot.track(str(path), run_id=rid)
    path.write_text("tested")
    snapshot.record_written(str(path), run_id=rid)
    state = case.store.get(rid)
    state.test_result = {"runner": "pytest", "exit_code": 0, "result_hash": "a" * 64}
    case.store.save(state)
    preview = await case.svc.rewind_session(
        case.agent, case.sid, run_id=rid, preview=True
    )
    assert case.store.get(rid).test_result
    response = await case.client.post(
        f"/api/agent/sessions/{case.sid}/rewind",
        json={"run_id": rid, "preview_token": preview["preview_token"]},
    )
    assert response.json()["deleted_files"] == [str(path.resolve())]
    assert case.store.get(rid).test_result is None
    (record,) = (
        await case.client.get(
            "/api/agent/continuity", params={"working_dir": str(case.root)}
        )
    ).json()
    assert record["verification"] == "unknown" and record["file_count"] == 0
