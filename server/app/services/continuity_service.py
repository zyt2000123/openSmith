"""Read-only project history and the preflight shared with actual recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException

from common.projects import project_root
from engine.execution import STEERING_BROKER, RunState, RunStateStore, RunStatus
from engine.tool.snapshot import FileSnapshot

from ..infrastructure.repositories.session_repo import SessionRepo
from ..schemas.run import ProjectRunOut, RunChangesOut, RunStateOut
from .run_state_service import owned_run


def _root(working_dir: str) -> Path:
    try:
        if not working_dir.strip():
            raise ValueError
        return project_root(working_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(422, "Working directory is unavailable") from exc


def _launch_root(state: RunState) -> Path | None:
    # Legacy states carry only working_dir. Resolve them without guessing if
    # that directory has vanished. New states retain the original boundary.
    if state.project:
        return Path(state.project)
    if state.working_dir:
        try:
            return project_root(state.working_dir)
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def _verify_directory(state: RunState, requested: Path | None) -> None:
    try:
        if not state.working_dir:
            raise ValueError
        physical = Path(state.working_dir).expanduser().resolve(strict=True)
        current = project_root(physical)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            409, "The original working directory is unavailable"
        ) from exc
    if (state.resolved_dir and physical != Path(state.resolved_dir)) or (
        state.project and current != Path(state.project)
    ):
        raise HTTPException(
            409, "The original working directory or project has changed"
        )
    if requested is not None and current != requested:
        raise HTTPException(
            409, "This task belongs to another project. Open its checkout first."
        )


def _changes(state: RunState, *, include_diff: bool = False) -> list[dict]:
    try:
        snapshot = FileSnapshot(state.session_id, create=False)
        return snapshot.describe_changes(state.run_id, include_diff=include_diff)
    except (ValueError, OSError, RuntimeError, TypeError) as exc:
        raise HTTPException(409, "The file checkpoint is unavailable") from exc


class ProjectContinuity:
    def __init__(
        self,
        store: RunStateStore | None,
        sessions: SessionRepo,
        validate_identity: Callable[[str], None],
        redact: Callable[[str], str],
    ):
        self.store = store
        self.sessions = sessions
        self.validate_identity = validate_identity
        self.redact = redact

    async def _session(self, agent_id: str, state: RunState, *, main: bool) -> dict:
        if not state.session_id:
            raise HTTPException(404, "Run is missing its session")
        session = await self.sessions.get_owned(state.session_id, agent_id)
        if not session:
            raise HTTPException(404, "Original session is no longer available")
        if main and session.get("session_kind") == "side":
            raise HTTPException(
                409, "A side conversation cannot be recovered as a main task"
            )
        return session

    async def _check(self, state: RunState, message: dict | None) -> None:
        if state.status not in {
            RunStatus.INCOMPLETE,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            raise HTTPException(409, f"Run cannot be resumed from {state.status.value}")
        if not state.identity_id:
            raise HTTPException(409, "Run is missing its execution identity")
        self.validate_identity(state.identity_id)
        if not state.message_id:
            raise HTTPException(
                409, "Run predates message-bound resume and cannot be resumed safely"
            )
        if (
            not message
            or message.get("role") != "user"
            or not isinstance(message.get("content"), str)
        ):
            raise HTTPException(409, "Run message is no longer available for resume")
        if STEERING_BROKER.active_run_id(state.session_id):
            raise HTTPException(409, "A run is still active in the original session")
        if not await self.sessions.is_current_turn(state.session_id, state.message_id):
            raise HTTPException(
                409,
                "Run has a newer user turn and cannot be resumed into this session safely",
            )

    async def target(
        self,
        agent_id: str,
        run_id: str,
        *,
        working_dir: str | None = None,
        session_id: str | None = None,
    ) -> tuple[RunState, dict]:
        state = await owned_run(self.store, agent_id, run_id)
        if session_id is not None and session_id != state.session_id:
            raise HTTPException(409, "The selected session does not match this run")
        await self._session(agent_id, state, main=working_dir is not None)
        user = (
            await self.sessions.get_message(state.session_id, state.message_id)
            if state.message_id
            else None
        )
        await self._check(state, user)
        if working_dir is not None or state.project:
            _verify_directory(
                state, _root(working_dir) if working_dir is not None else None
            )
        return state, user

    async def inspect(
        self, agent_id: str, run_id: str, working_dir: str
    ) -> RunStateOut:
        state = await owned_run(self.store, agent_id, run_id)
        _verify_directory(state, _root(working_dir))
        await self._session(agent_id, state, main=True)
        user = (
            await self.sessions.get_message(state.session_id, state.message_id)
            if state.message_id
            else None
        )
        try:
            await self._check(state, user)
        except HTTPException as exc:
            return RunStateOut(**state.to_dict(), resume_blocked=str(exc.detail))
        return RunStateOut(**state.to_dict())

    async def changes(
        self, agent_id: str, run_id: str, working_dir: str
    ) -> RunChangesOut:
        state = await owned_run(self.store, agent_id, run_id)
        _verify_directory(state, _root(working_dir))
        await self._session(agent_id, state, main=True)
        files = await asyncio.to_thread(_changes, state, include_diff=True)
        for entry in files:
            entry["diff"] = self.redact(entry["diff"])
        return RunChangesOut(run_id=state.run_id, files=files)

    async def recent(
        self,
        agent_id: str,
        working_dir: str,
        session_id: str | None,
        limit: int,
    ) -> list[ProjectRunOut]:
        root = _root(working_dir)
        if self.store is None:
            raise HTTPException(503, "Run state is temporarily unavailable")

        def candidates():
            states = [
                state
                for state in self.store.list_states()
                if state.agent_id == agent_id
                and state.session_id
                and (session_id is None or session_id == state.session_id)
                and _launch_root(state) == root
            ]
            return sorted(states, key=lambda s: (s.updated_at, s.run_id), reverse=True)

        result = []
        for state in await asyncio.to_thread(candidates):
            try:
                session = await self._session(agent_id, state, main=True)
            except HTTPException:
                # Deleted sessions and temporary side chats have no main work to resume.
                continue
            result.append(await self._describe(state, session, root))
            if len(result) >= limit:
                break
        return result

    async def _describe(
        self, state: RunState, session: dict, root: Path
    ) -> ProjectRunOut:
        user = (
            await self.sessions.get_message(state.session_id, state.message_id)
            if state.message_id
            else None
        )
        raw = (
            user.get("content")
            if user and user.get("role") == "user"
            else session.get("title")
        )
        title = " ".join(self.redact(str(raw or "Untitled task")).split())[:120]
        files = []
        blocked = None
        unavailable = False
        try:
            _verify_directory(state, root)
            files = await asyncio.to_thread(_changes, state)
        except HTTPException as exc:
            blocked = str(exc.detail)
            unavailable = True
        if not blocked:
            try:
                await self._check(state, user)
            except HTTPException as exc:
                blocked = str(exc.detail)
        conflicts = sum(f["status"] == "conflict" for f in files)
        unknown = sum(f["status"] in ("legacy", "failed") for f in files)
        evidence = None if conflicts or unknown or unavailable else state.test_result
        return ProjectRunOut(
            run_id=state.run_id,
            session_id=state.session_id,
            title=title,
            status=state.status.value,
            reason=self.redact(state.reason) if state.reason else None,
            updated_at=state.updated_at,
            resumable=blocked is None,
            resume_blocked=blocked,
            file_count=len(files),
            conflict_count=conflicts,
            edited_count=sum(f["edited"] for f in files),
            unavailable_count=unknown,
            verification="unknown"
            if not evidence
            else ("passed" if evidence["exit_code"] == 0 else "failed"),
            test_runner=evidence["runner"] if evidence else None,
            test_exit_code=evidence["exit_code"] if evidence else None,
        )
