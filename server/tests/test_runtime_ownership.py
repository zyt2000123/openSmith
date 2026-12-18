"""Ordinary and daemon servers must arbitrate the data root, not a port."""
from __future__ import annotations

import asyncio
import socket
import time
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app import daemon, main
from common import config
from common.paths import AppPaths
from engine.execution import RunStateStore, RunStatus


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path.resolve()))
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    config.reset_paths(AppPaths.defaults())
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return daemon.Daemon(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_another_server_cannot_recover_a_live_run_or_clear_approval(isolated_home):
    owner = isolated_home
    owner.run('start')
    try:
        store = RunStateStore(config.PATHS.agent_dir)
        running, pending = uuid4().hex, uuid4().hex
        for run_id in (running, pending):
            store.create(run_id, agent_id='smith')
            store.transition(run_id, RunStatus.RUNNING)
        store.request_approval(pending, approval_id='keep', tool_name='write_file', level='high', reason='test')
        # Exercise the same ASGI lifespan as `uvicorn ... --port <different port>`.
        with pytest.raises(RuntimeError, match='already owns'):
            async with main.lifespan(main.app):
                pass
        assert store.get(running).status == RunStatus.RUNNING
        assert store.get(pending).status == RunStatus.WAITING_APPROVAL
        assert store.get(pending).approval_id == 'keep'
        assert 'running' in owner.run('status')
    finally:
        owner.run('stop')
    # A real owner exit must release the lease. Only now is recovery correct.
    async with main.lifespan(main.app):
        assert store.get(running).reason == 'server_restarted'
        assert store.get(pending).status == RunStatus.CANCELLED


@pytest.mark.asyncio
async def test_contender_does_not_enter_startup_or_teardown(isolated_home, monkeypatch):
    async with main.lifespan(main.app):
        with monkeypatch.context() as m:
            token, db, close = Mock(), AsyncMock(), AsyncMock()
            m.setattr(main, 'get_local_token', token)
            m.setattr(main, 'get_app_db', db)
            m.setattr(main, 'close_db', close)
            with pytest.raises(RuntimeError, match='already owns'):
                async with main.lifespan(main.app):
                    pass
            token.assert_not_called()
            db.assert_not_called()
            close.assert_not_called()


@pytest.mark.asyncio
async def test_failed_startup_and_interrupted_lifespan_release_ownership(isolated_home, monkeypatch):
    original_close = main.close_db
    close = AsyncMock(wraps=original_close)
    monkeypatch.setattr(main, 'close_db', close)
    with monkeypatch.context() as m:
        m.setattr(main, 'load_runtime_identity_catalog', Mock(side_effect=ValueError('invalid catalog')))
        with pytest.raises(ValueError, match='invalid catalog'):
            async with main.lifespan(main.app):
                pass
    close.assert_awaited_once()
    with pytest.raises(asyncio.CancelledError):
        async with main.lifespan(main.app):
            raise asyncio.CancelledError
    assert close.await_count == 2
    async with main.lifespan(main.app):
        pass
    assert close.await_count == 3


@pytest.mark.asyncio
async def test_scheduler_waits_for_daemon_handoff_and_never_runs_on_abandon(isolated_home, monkeypatch):
    called = asyncio.Event()

    async def scheduler(_progress):
        called.set()
        await asyncio.Future()

    monkeypatch.setattr(main, "run_scheduler", scheduler)
    gate = main.DaemonStartup()
    monkeypatch.setattr(main.app.state, "daemon_startup", gate, raising=False)
    async with main.lifespan(main.app):
        await asyncio.sleep(0)
        assert not called.is_set()
    assert not called.is_set()
    async with main.lifespan(main.app):
        await gate.prepare()
        await asyncio.sleep(0)
        assert not called.is_set()
        gate.ready.set()
        await asyncio.wait_for(called.wait(), 2)


def test_reject_before_handoff_preserves_live_runs_approvals_and_database(isolated_home):
    """A compatibility probe isn't a restart: it must not recover a prior run."""
    from http.client import HTTPConnection

    paths = config.PATHS
    store = RunStateStore(paths.agent_dir)
    live, pending = uuid4().hex, uuid4().hex
    for run_id in (live, pending):
        store.create(run_id, agent_id="smith")
        store.transition(run_id, RunStatus.RUNNING)
    store.request_approval(pending, approval_id="keep", tool_name="write_file", level="high", reason="test")
    files = {file: file.read_bytes() for file in store.root.iterdir()}

    def reject(nonce):
        assert isolated_home._health(nonce)["status"] == "starting"
        # Even the auth dependency can write a token. Exercise it on a clean profile.
        conn = HTTPConnection("127.0.0.1", isolated_home.port, timeout=3)
        try:
            conn.request("GET", "/api/agent", headers={"Authorization": "Bearer synthetic"})
            response = conn.getresponse()
            assert response.status in (401, 503)
            response.read()
        finally:
            conn.close()
        raise RuntimeError("reject incompatible daemon")

    try:
        with pytest.raises(RuntimeError, match="reject incompatible"):
            isolated_home.run("start", confirm=reject)
        assert store.get(live).status == RunStatus.RUNNING
        assert store.get(pending).approval_id == "keep"
        assert {file: file.read_bytes() for file in store.root.iterdir()} == files
        assert not paths.sqlite_path.exists()
        assert not (paths.data_dir / "auth_token").exists()
        # Success may be reported only once recovery really finished.
        assert "started" in isolated_home.run("start")
        assert paths.sqlite_path.exists()
        assert (paths.data_dir / "auth_token").is_file()
        assert store.get(live).reason == "server_restarted"
        assert store.get(pending).status == RunStatus.CANCELLED
        assert store.get(pending).approval_id is None
    finally:
        isolated_home.run("stop")


def test_refused_boot_does_not_migrate_an_existing_database(isolated_home):
    import sqlite3

    db = config.PATHS.sqlite_path
    db.parent.mkdir(exist_ok=True, mode=0o700)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sentinel (value TEXT)")
        conn.execute("INSERT INTO sentinel VALUES ('original')")
    conn.close()
    before = db.read_bytes()

    def decline(_nonce):
        raise RuntimeError("not accepted")

    try:
        with pytest.raises(RuntimeError, match="not accepted"):
            isolated_home.run("start", confirm=decline)
        assert db.read_bytes() == before, "schema changed before shell confirmation"
        assert not list(db.parent.glob("*-wal"))
    finally:
        isolated_home.run("stop")


def test_failed_activation_never_reports_ready_and_releases_ownership(isolated_home):
    """Consent is not success: even after consent, SQLite may refuse to open."""
    db = config.PATHS.sqlite_path
    db.parent.mkdir(mode=0o700, exist_ok=True)
    broken = b"not a database" * 100
    db.write_bytes(broken)
    confirmed = []
    try:
        with pytest.raises(RuntimeError, match="initialization failed"):
            isolated_home.run("start", confirm=confirmed.append)
        assert len(confirmed) == 1
        assert db.read_bytes() == broken
        assert "stopped" in isolated_home.run("status")
        assert "initialization failed" in isolated_home.run("logs")
        with isolated_home._listen():
            pass
        db.rename(db.with_suffix(".preserved"))
        assert "started" in isolated_home.run("start")
        assert "running" in isolated_home.run("status")
    finally:
        isolated_home.run("stop")


@pytest.mark.asyncio
async def test_handoff_peer_loss_during_activation(isolated_home, monkeypatch):
    """A controller may die after sending consent but before receiving the ACK."""
    from types import SimpleNamespace

    entered, cancelled = asyncio.Event(), asyncio.Event()
    gate = main.DaemonStartup()
    server = SimpleNamespace(started=True, should_exit=False)
    scheduler = AsyncMock()

    async def slow_activation():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(main.app.state, "daemon_startup", gate, raising=False)
    monkeypatch.setattr(main, "_prepare_runtime", slow_activation)
    monkeypatch.setattr(main, "run_scheduler", scheduler)
    controller, worker = socket.socketpair()
    with controller, worker:
        async with main.lifespan(main.app):
            guard = asyncio.create_task(daemon._await_handoff(worker, gate, server, time.monotonic() + 10))
            try:
                controller.sendall(b"1")
                await asyncio.wait_for(entered.wait(), 2)
                controller.close()
                done, _ = await asyncio.wait({guard}, timeout=1)
                assert guard in done, "slow activation ignored controller EOF"
                assert server.should_exit and cancelled.is_set()
                assert not gate.ready.is_set()
                scheduler.assert_not_awaited()
            finally:
                guard.cancel()
                await asyncio.gather(guard, return_exceptions=True)
    assert gate.activation is None


@pytest.mark.asyncio
async def test_scheduler_error_does_not_abandon_backfill_cleanup(isolated_home, monkeypatch):
    started, failed = asyncio.Event(), asyncio.Event()
    draining, release = asyncio.Event(), asyncio.Event()
    order = []

    async def backfill():
        started.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()
            order.append("backfill closed")

    async def scheduler(_progress):
        await started.wait()
        failed.set()
        raise RuntimeError("test scheduler failed")

    async def close():
        order.append("database closed")

    async def serve():
        async with main.lifespan(main.app):
            await asyncio.wait_for(failed.wait(), 2)

    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", backfill)
    monkeypatch.setattr(main, "run_scheduler", scheduler)
    monkeypatch.setattr(main, "close_db", close)
    lifecycle = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(draining.wait(), 2)
        with pytest.raises(RuntimeError, match="already owns"):
            with main.claim_directory(config.PATHS.data_dir):
                pass
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="test scheduler failed"):
            await asyncio.wait_for(lifecycle, 2)
    assert order == ["backfill closed", "database closed"]


@pytest.mark.asyncio
async def test_shutdown_joins_turn_maintenance_before_closing_clients_and_unlocking(isolated_home, monkeypatch):
    from engine.memory import MemoryMaintenanceService

    memory = config.PATHS.agent_dir / "projects" / ("a" * 64) / "memory"
    service = MemoryMaintenanceService(Mock(), defer_maintenance=True)
    started, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def compile_memory(self, memory_dir):
        started.set()
        try:
            await release.wait()
        finally:
            closing.set()
            await release.wait()
            order.append("maintenance")

    async def stop_runs():
        # A final turn can still enqueue work during automatic task teardown.
        await service._schedule_compilation(memory)
        await asyncio.wait_for(started.wait(), 2)
        order.append("runs")

    async def close_clients():
        order.append("clients")

    async def serve():
        async with main.lifespan(main.app):
            pass

    monkeypatch.setattr(MemoryMaintenanceService, "_run_compilation_unlocked", compile_memory)
    monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
    monkeypatch.setattr(main, "_sync_token_stats", AsyncMock())
    monkeypatch.setattr(main, "run_scheduler", AsyncMock())
    monkeypatch.setattr(main, "cancel_background_runs", stop_runs)
    monkeypatch.setattr(main, "close_shared_llm_clients", close_clients)
    lifecycle = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(closing.wait(), 2)
        assert order == ["runs"]
        with pytest.raises(RuntimeError, match="already owns"):
            with main.claim_directory(config.PATHS.data_dir):
                pass
    finally:
        release.set()
        await asyncio.wait_for(lifecycle, 3)
        await service.wait_for_pending_tasks(memory)
    assert order == ["runs", "maintenance", "clients"]
    assert service.needs_idle_tick(memory)


@pytest.mark.asyncio
@pytest.mark.parametrize("backfill", [False, True], ids=["startup", "dedicated-backfill"])
async def test_cancelled_setup_retains_ownership_while_thread_writes(isolated_home, monkeypatch, backfill):
    import threading

    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()

    def slow_setup(self):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        (self.data_dir / "finished-setup").write_text("done")

    async def serve():
        async with main.lifespan(main.app):
            if not backfill:
                pytest.fail("cancelled startup became ready")
            await asyncio.Future()

    if backfill:
        # Let the real stats backfill be the only task opening a connection.
        monkeypatch.setattr(main, "_prepare_runtime", AsyncMock())
        monkeypatch.setattr(main, "run_scheduler", AsyncMock())
    monkeypatch.setattr(AppPaths, "ensure_base_dirs", slow_setup)
    startup = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(2):
            startup.cancel()
            done, _ = await asyncio.wait({startup}, timeout=0.1)
            assert not done, "runtime unlocked before synchronous file copy finished"
        with pytest.raises(RuntimeError, match="already owns"):
            with main.claim_directory(config.PATHS.data_dir):
                pass
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(startup, 3)
    with main.claim_directory(config.PATHS.data_dir):
        assert (config.PATHS.data_dir / "finished-setup").is_file()
        assert not config.PATHS.sqlite_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["activation", "backfill", "background", "database"])
async def test_repeated_exit_waits_for_cleanup(isolated_home, monkeypatch, phase):
    """A second cancellation must not cut short a cleanup already in progress."""
    gate = main.DaemonStartup()
    started, closing, release, finished = (asyncio.Event() for _ in range(4))

    async def finish(name):
        if phase == name:
            closing.set()
            await release.wait()
            finished.set()

    async def block(name):
        started.set()
        try:
            await asyncio.Future()
        finally:
            await finish(name)

    async def prepare():
        if phase == "activation":
            await block("activation")

    async def serve():
        async with main.lifespan(main.app):
            gate.confirmed.set()
            if phase != "activation":
                await gate.activation
                gate.ready.set()
            await asyncio.Future()

    monkeypatch.setattr(main.app.state, "daemon_startup", gate, raising=False)
    monkeypatch.setattr(main, "_prepare_runtime", prepare)
    monkeypatch.setattr(main, "_sync_token_stats", lambda: block("backfill"))
    monkeypatch.setattr(main, "run_scheduler", AsyncMock())
    monkeypatch.setattr(main, "cancel_background_runs", lambda: finish("background"))
    monkeypatch.setattr(main, "close_db", lambda: finish("database"))
    service = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(started.wait(), 2)
        service.cancel()
        await asyncio.wait_for(closing.wait(), 2)
        for _ in range(2):
            service.cancel()
            done, _ = await asyncio.wait({service}, timeout=0.05)
            assert not done, f"interrupted {phase} cleanup released ownership"
        with pytest.raises(RuntimeError, match="already owns"):
            with main.claim_directory(config.PATHS.data_dir):
                pass
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(service, 3)
    assert finished.is_set() and gate.activation is None
    with main.claim_directory(config.PATHS.data_dir):
        pass
