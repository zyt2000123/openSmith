from __future__ import annotations

from typing import Literal

from engine.safety.approval_mode import ApprovalMode
from pydantic import BaseModel, Field, StrictBool


class ApprovalDecision(BaseModel):
    approval_id: str = Field(min_length=1, max_length=128)
    approved: StrictBool


class RunStateOut(BaseModel):
    run_id: str
    agent_id: str
    session_id: str | None = None
    identity_id: str | None = None
    approval_mode: ApprovalMode = "default"
    mode_profile: str | None = None
    status: str
    created_at: str
    updated_at: str
    event_seq: int
    last_event_type: str | None = None
    current_skill: str | None = None
    current_tool: str | None = None
    reason: str | None = None
    error: str | None = None
    approval_id: str | None = None
    approval_tool: str | None = None
    approval_level: str | None = None
    approval_reason: str | None = None
    resume_blocked: str | None = None


class ResumeRequest(BaseModel):
    working_dir: str = Field(min_length=1, max_length=4096)
    session_id: str = Field(min_length=1, max_length=128)


class ProjectRunOut(BaseModel):
    run_id: str
    session_id: str
    title: str
    status: str
    updated_at: str
    reason: str | None
    resumable: bool
    resume_blocked: str | None
    file_count: int
    edited_count: int
    conflict_count: int
    unavailable_count: int
    verification: Literal["unknown", "passed", "failed"]
    test_runner: str | None
    test_exit_code: int | None


class FileChangeOut(BaseModel):
    path: str
    existed: bool
    status: Literal["ready", "conflict", "failed", "legacy"]
    edited: bool
    reason: str
    diff: str


class RunChangesOut(BaseModel):
    run_id: str
    files: list[FileChangeOut]
