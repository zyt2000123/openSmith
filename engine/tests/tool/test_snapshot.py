from __future__ import annotations

from pathlib import Path

import pytest

import engine.tool.snapshot as snapshot_mod
from engine.tool.snapshot import _MAX_VERSIONS_PER_FILE, FileSnapshot, get_snapshot


@pytest.fixture()
def snap(tmp_path: Path, monkeypatch) -> FileSnapshot:
    """FileSnapshot writing backups under tmp_path instead of ~/.agent-smith."""
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    return FileSnapshot("test-session")


def test_track_and_rewind_restores_previous_content(snap: FileSnapshot, tmp_path: Path):
    target = tmp_path / "file.txt"
    target.write_text("v1", encoding="utf-8")

    assert snap.track(str(target))
    target.write_text("v2", encoding="utf-8")

    assert snap.rewind(str(target))
    assert target.read_text(encoding="utf-8") == "v1"


def test_track_caps_versions_and_prunes_backup_files(snap: FileSnapshot, tmp_path: Path):
    target = tmp_path / "file.txt"
    extra = 5

    for i in range(_MAX_VERSIONS_PER_FILE + extra):
        target.write_text(f"content-{i}", encoding="utf-8")
        assert snap.track(str(target))

    import os

    resolved = os.path.realpath(str(target))
    versions = snap._tracked[resolved]
    assert len(versions) == _MAX_VERSIONS_PER_FILE
    # Pruned backups are removed from disk; surviving ones still exist.
    assert all((snap._backup_dir / name).is_file() for name in versions)
    assert len(list(snap._backup_dir.iterdir())) == _MAX_VERSIONS_PER_FILE

    # After pruning, new backups must not collide with surviving names
    # (regression: version numbers derived from len(versions) would reuse
    # and overwrite a still-referenced backup).
    target.write_text("newest", encoding="utf-8")
    assert snap.track(str(target))
    assert len(set(snap._tracked[resolved])) == _MAX_VERSIONS_PER_FILE

    # rewind restores the content saved by the latest track call
    target.write_text("clobbered", encoding="utf-8")
    assert snap.rewind(str(target))
    assert target.read_text(encoding="utf-8") == "newest"


def test_track_missing_file_marks_creation_and_rewind_deletes(
    snap: FileSnapshot, tmp_path: Path
):
    target = tmp_path / "new.txt"
    assert snap.track(str(target))  # file does not exist yet
    target.write_text("created", encoding="utf-8")

    assert snap.rewind(str(target))
    assert not target.exists()


def test_get_snapshot_reuses_session_instance(tmp_path: Path, monkeypatch):
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", {})

    first = snapshot_mod.get_snapshot("s1")
    assert snapshot_mod.get_snapshot("s1") is first
    assert snapshot_mod.get_snapshot("s2") is not first


def test_snapshot_rejects_traversal_session_ids():
    with pytest.raises(ValueError):
        FileSnapshot("../escape")
    with pytest.raises(ValueError):
        get_snapshot("..")


def test_run_checkpoint_multi_edit_restores_pre_run_content_and_deletes_new_file(
    snap: FileSnapshot, tmp_path: Path
):
    existing = tmp_path / "app.py"
    existing.write_text("v0\n", encoding="utf-8")
    created = tmp_path / "new_module.py"

    # Multiple edits to existing file + one new file within the same run_id
    assert snap.track(str(existing), run_id="run-1")
    existing.write_text("v1\n", encoding="utf-8")
    snap.record_written(str(existing), run_id="run-1")
    assert snap.track(str(existing), run_id="run-1")
    existing.write_text("v2\n", encoding="utf-8")
    snap.record_written(str(existing), run_id="run-1")
    assert snap.track(str(created), run_id="run-1")
    created.write_text("created\n", encoding="utf-8")
    snap.record_written(str(created), run_id="run-1")

    checkpoints = snap.list_checkpoints()
    assert len(checkpoints) == 1
    assert checkpoints[0]["run_id"] == "run-1"
    assert len(checkpoints[0]["files"]) == 2

    outcome = snap.rewind_run("run-1")
    assert outcome["rewound"] is True
    assert outcome["run_id"] == "run-1"
    assert existing.read_text(encoding="utf-8") == "v0\n"
    assert not created.exists()
    assert len(outcome["restored_files"]) == 1
    assert len(outcome["deleted_files"]) == 1
    assert snap.list_checkpoints() == []


def test_run_checkpoint_persists_manifest_across_instances(tmp_path: Path, monkeypatch):
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    target = tmp_path / "config.yaml"
    target.write_text("port: 8000\n", encoding="utf-8")

    first = FileSnapshot("persist-session")
    assert first.track(str(target), run_id="run-a")
    target.write_text("port: 9000\n", encoding="utf-8")
    first.record_written(str(target), run_id="run-a")

    # Re-instantiate as if server restarted
    reloaded = FileSnapshot("persist-session")
    cps = reloaded.list_checkpoints()
    assert [cp["run_id"] for cp in cps] == ["run-a"]

    outcome = reloaded.rewind_run()
    assert outcome["rewound"] is True
    assert outcome["run_id"] == "run-a"
    assert target.read_text(encoding="utf-8") == "port: 8000\n"


def test_tool_registry_execute_records_pre_write_snapshot_under_context(
    tmp_path: Path, monkeypatch
):
    import asyncio
    import common.config
    from engine.tool.interface import ToolCall
    from engine.tool.registry import ToolRegistry
    from engine.tool.snapshot import use_snapshot_context

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", {})

    target = tmp_path / "hello.txt"
    target.write_text("before", encoding="utf-8")

    async def write_file(path: str, content: str) -> str:
        Path(path).write_text(content, encoding="utf-8")
        return "ok"

    registry = ToolRegistry()
    registry.register(
        "write_file",
        "Write file",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        write_file,
        is_write_tool=True,
        side_effect="write",
        path_args=("path",),
    )

    async def run():
        with use_snapshot_context("reg-sess", "run-xyz"):
            res = await registry.execute(
                ToolCall(
                    id="c1",
                    name="write_file",
                    arguments={"path": str(target), "content": "after"},
                )
            )
            assert not res.is_error

    asyncio.run(run())
    assert target.read_text(encoding="utf-8") == "after"

    snap = get_snapshot("reg-sess")
    outcome = snap.rewind_run("run-xyz")
    assert outcome["rewound"] is True
    assert target.read_text(encoding="utf-8") == "before"



def _write(snap, path, run_id, text):
    assert snap.track(str(path), run_id=run_id)
    path.write_text(text)
    snap.record_written(str(path), run_id=run_id)


def test_undo_requires_reverse_order_even_when_postimages_match(snap, tmp_path):
    target = tmp_path / "app.py"
    target.write_text("start")
    _write(snap, target, "first", "same")
    _write(snap, target, "second", "same")
    assert snap.rewind_run("first")["conflict_files"] == [str(target.resolve())]
    assert target.read_text() == "same"
    assert snap.rewind_run("second")["rewound"]
    assert snap.rewind_run("first")["rewound"]
    assert target.read_text() == "start"


def test_undo_partial_failure_consumes_only_successful_entries(snap, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for path in (a, b):
        path.write_text("start")
        _write(snap, path, "run", "changed")
    (snap._backup_dir / snap._tracked[str(b.resolve())][0]).unlink()
    outcome = snap.rewind_run()
    assert not outcome["rewound"]
    assert outcome["failed_files"] == [str(b.resolve())]
    assert outcome["restored_files"] == [str(a.resolve())]
    assert a.read_text() == "start" and b.read_text() == "changed"
    assert FileSnapshot(snap.session_id).list_checkpoints()[0]["file_count"] == 1


def test_preview_is_read_only_and_rechecks_current_file(snap, tmp_path):
    target = tmp_path / "app.py"
    target.write_text("start\n")
    _write(snap, target, "run", "changed\n")
    preview = snap.preview_run()
    assert target.read_text() == "changed\n"
    assert "+start" in preview["files"][0]["diff"]
    target.write_text("edited")
    outcome = snap.rewind_run("run", preview_token=preview["preview_token"])
    assert not outcome["rewound"] and outcome["reason"] == "preview_changed"
    assert target.read_text() == "edited"


def test_legacy_manifest_requires_matching_preview_and_manual_consent(snap, tmp_path):
    import json

    target = tmp_path / "legacy"
    _write(snap, target, "old", "original")
    manifest = json.loads(snap._manifest_path.read_text())
    entry = manifest["checkpoints"][0]["files"][0]
    del entry["post_sha256"]
    snap._manifest_path.write_text(json.dumps(manifest))
    old = FileSnapshot(snap.session_id)
    assert not old.rewind_run()["rewound"]
    assert not old.rewind_run(confirm_legacy=True)["rewound"]
    preview = old.preview_run()
    assert preview["files"][0]["status"] == "legacy"
    assert old.rewind_run("old", preview_token=preview["preview_token"], confirm_legacy=True)["rewound"]
    assert not target.exists()


def test_failed_write_or_replaced_path_cannot_be_confirmed_as_legacy(snap, tmp_path):
    target = tmp_path / "app.py"
    assert snap.track(str(target), run_id="pending")
    target.write_text("manual")
    assert snap.preview_run()["files"][0]["status"] == "conflict"
    _write(snap, target, "second", "current")
    other = tmp_path / "elsewhere"
    other.write_text("current")
    target.unlink()
    target.symlink_to(other)
    assert not snap.rewind_run()["rewound"]
    assert target.is_symlink() and other.read_text() == "current"
