"""One resident user context and independently recoverable project histories."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.projects import project_root
from engine.memory import list_snapshots, restore_snapshot, save_conversation_memory
from engine.memory._snapshot import snapshot_views
from engine.memory.compile import (
    _MEMORY_POLICY,
    _commit_view,
    _empty_view_document,
    ensure_durable_template,
)
from engine.memory.migrate import import_legacy
from engine.memory.projects import context_root, project_memory_dir, project_memory_dirs


def _repositories(tmp_path: Path):
    a, b = tmp_path / "alpha", tmp_path / "beta"
    (a / ".git").mkdir(parents=True)
    b.mkdir()
    (b / ".git").write_text("gitdir: worktree")
    (a / "src").mkdir()
    return tmp_path / "profile", a, b


def test_git_subdirs_symlinks_and_plain_directories(tmp_path):
    profile, a, b = _repositories(tmp_path)
    link = tmp_path / "alias"
    link.symlink_to(a / "src")
    assert project_root(link) == a.resolve()
    assert project_memory_dir(profile, a) == project_memory_dir(profile, link)
    assert project_memory_dir(profile, a) != project_memory_dir(profile, b)
    plain = tmp_path / "notes"
    (plain / "one").mkdir(parents=True)
    assert project_root(plain / "one") == (plain / "one").resolve()
    (plain / ".smith").mkdir()
    assert project_root(plain / "one") == plain.resolve()
    assert not profile.exists()


def test_refuse_redirected_project_store(tmp_path):
    profile, a, b = _repositories(tmp_path)
    profile.mkdir()
    (profile / "projects").symlink_to(b)
    with pytest.raises(ValueError):
        project_memory_dir(profile, a)
    assert list(project_memory_dirs(profile)) == []


@pytest.mark.asyncio
async def test_memory_snapshots_and_forgetting_are_local(tmp_path):
    profile, a, b = _repositories(tmp_path)
    alpha, beta = (project_memory_dir(profile, repo) for repo in (a, b))
    for path, manager in ((alpha, "pnpm"), (beta, "npm")):
        assert ensure_durable_template(path)
        await save_conversation_memory(path.parent, "check dependencies", manager, True)
        (path / "durable.md").write_text(manager)
        snapshot_views(path.parent, manager)
    assert set(project_memory_dirs(profile)) == {alpha, beta}
    snap = list_snapshots(alpha.parent)[0]
    assert context_root(alpha) == context_root(beta) == profile
    context = _empty_view_document(_MEMORY_POLICY, "context")
    _commit_view(
        _MEMORY_POLICY, "context", alpha, existing="", draft=context, review_rounds=1
    )
    assert (profile / "context.md").read_text() == context
    assert not (alpha.parent / "context.md").exists()
    await save_conversation_memory(alpha.parent, "忘记这个项目的依赖约定", "ack", False)
    entries = (alpha / "recent.jsonl").read_text().splitlines()
    assert json.loads(entries[-1])["scope"] == "project"
    assert "pnpm" not in (beta / "recent.jsonl").read_text()
    (alpha / "durable.md").write_text("v2")
    assert restore_snapshot(alpha.parent, snap.ref)
    assert (alpha / "durable.md").read_text() == "pnpm"
    assert (beta / "durable.md").read_text() == "npm"
    assert (profile / "context.md").read_text() == context
    assert not restore_snapshot(beta.parent, snap.ref)


def test_legacy_import_requires_opt_in_and_preserves_originals(tmp_path):
    profile, a, b = _repositories(tmp_path)
    old = profile / "memory"
    old.mkdir(parents=True)
    legacy = _empty_view_document(_MEMORY_POLICY, "durable") + "\n- Old project\n"
    (old / "durable.md").write_text(legacy)
    events = (
        '{"scope":"user","task":"language"}\n{"scope":"project","task":"use pnpm"}\n'
    )
    (old / "recent.jsonl").write_text(events)
    alpha = project_memory_dir(profile, a)
    assert import_legacy(profile, a)["project_events"] == 1
    assert not alpha.exists()
    ensure_durable_template(alpha)
    import_legacy(profile, a, apply=True)
    assert (alpha / "durable.md").read_text() == legacy
    assert "language" not in (alpha / "recent.jsonl").read_text()
    assert "pnpm" in (alpha / "recent.jsonl").read_text()
    with pytest.raises(ValueError):
        import_legacy(profile, b, apply=True)
    assert not (project_memory_dir(profile, b) / "durable.md").exists()
    assert (old / "durable.md").read_text() == legacy
    assert (old / "recent.jsonl").read_text() == events


@pytest.mark.asyncio
async def test_shared_preferences_never_include_the_project_summary(tmp_path):
    from engine.memory.compile import _entries_for_view

    profile, a, _ = _repositories(tmp_path)
    memory = project_memory_dir(profile, a)
    for task, signals in [
        ("以后默认用中文回答", []),
        ("check ALPHA work", ["language=zh"]),
        ("忘记我的语言偏好", []),
        ("在这个项目里我希望使用 pnpm", []),
        ("actually use npm", []),
    ]:
        await save_conversation_memory(
            memory.parent, task, "ALPHA details", True, learning_signals=signals
        )
    events = [
        json.loads(row) for row in (memory / "recent.jsonl").read_text().splitlines()
    ]
    context = _entries_for_view(events, "context", scoped=True)
    assert [e["kind"] for e in context] == ["preference", "pattern", "forget"]
    assert "ALPHA" not in str(context)
    project = _entries_for_view(events, "durable", scoped=True)
    assert all(e["scope"] == "project" for e in project)
    assert any(e["kind"] == "correction" for e in project)


def test_shared_context_conflict_preserves_the_first_writer(tmp_path):
    from engine.memory.compile import _commit_context

    profile, a, b = _repositories(tmp_path)
    alpha, beta = (project_memory_dir(profile, repo) for repo in (a, b))
    for memory in (alpha, beta):
        ensure_durable_template(memory)
    target = profile / "context.md"
    doc = _empty_view_document(_MEMORY_POLICY, "context")
    _commit_context(alpha, target, "", doc, 1, [])
    with pytest.raises(RuntimeError, match="changed during review"):
        _commit_context(beta, target, "", doc + "\n- other\n", 1, [])
    assert target.read_text() == doc
    assert not (beta / ".compile_offset_context").exists()


def test_interrupted_import_retries_only_into_original_empty_checkout(
    tmp_path, monkeypatch
):
    from engine.memory import migrate

    profile, a, b = _repositories(tmp_path)
    src = profile / "memory"
    src.mkdir(parents=True)
    (src / "durable.md").write_text(
        _empty_view_document(_MEMORY_POLICY, "durable") + "\n- A only\n"
    )
    (src / "recent.jsonl").write_text(
        '{"scope":"user"}\n{"scope":"project","task":"old"}\n{"scope":"project","task":"new"}\n'
    )
    (src / ".compile_offset").write_text("2")
    original = migrate.atomic_write_text

    def interrupted(path, value):
        if path.name == "recent.jsonl":
            raise OSError("disk full")
        original(path, value)

    with monkeypatch.context() as m:
        m.setattr(migrate, "atomic_write_text", interrupted)
        with pytest.raises(OSError, match="disk full"):
            import_legacy(profile, a, apply=True)
    with pytest.raises(ValueError, match="another checkout"):
        import_legacy(profile, b, apply=True)
    assert import_legacy(profile, a, apply=True)["applied"]
    alpha = project_memory_dir(profile, a)
    assert (alpha / ".compile_offset").read_text() == "1"
    assert (alpha / ".compile_offset_context").read_text() == "2"
    assert (alpha / ".compile_pending").exists()
    assert not import_legacy(profile, a, apply=True)["applied"]
    (alpha / "durable.md").write_text("local edits")
    with pytest.raises(ValueError, match="already contains"):
        import_legacy(profile, a, apply=True)
    assert (alpha / "durable.md").read_text() == "local edits"


def test_refuse_project_evidence_redirect(tmp_path):
    profile, a, b = _repositories(tmp_path)
    memory = project_memory_dir(profile, a)
    memory.mkdir(parents=True)
    (memory / "recent.jsonl").symlink_to(b / "recent.jsonl")
    with pytest.raises(ValueError):
        project_memory_dir(profile, a)
    assert list(project_memory_dirs(profile)) == []


def test_restore_rebases_project_cursor_without_replaying_preferences(tmp_path):
    profile, a, _ = _repositories(tmp_path)
    alpha = project_memory_dir(profile, a)
    ensure_durable_template(alpha)
    (alpha / "recent.jsonl").write_text('{"scope":"user"}\n{"scope":"project"}\n')
    (alpha / ".compile_offset").write_text("1")
    snapshot_views(alpha.parent, "past")
    past = list_snapshots(alpha.parent)[0]
    (alpha / "recent.jsonl").write_text("{}\n" * 7)
    (alpha / ".compile_offset").write_text("7")
    (alpha / ".compile_offset_context").write_text("7")
    assert restore_snapshot(alpha.parent, past.ref)
    assert (alpha / ".compile_offset").read_text() == "1"
    assert (alpha / ".compile_offset_context").read_text() == "2"
