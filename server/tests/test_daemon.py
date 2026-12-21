"""Daemon tests never use the developer's home, login services or port 8140."""
import os
import socket
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import daemon
from common import config
from common.paths import AppPaths


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    config.reset_paths(AppPaths.defaults())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return daemon.Daemon(port)


def test_lifecycle_survives_launcher_reuses_restarts_and_stops(isolated):
    service = isolated
    assert "stopped" in service.run("status")
    assert "stopped" in service.run("stop")
    assert not service.run("logs").strip()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            launches = list(pool.map(service.run, ["start", "start"]))
        assert sum("already" in result for result in launches) == 1
        status = service.run("status")
        assert "running" in status and str(service.port) in status
        assert "running" in service.run("status")
        assert "Uvicorn" in service.run("logs") or "server process" in service.run("logs")
        assert stat.S_IMODE(service.root.stat().st_mode) == 0o700
        for file in service.root.iterdir():
            assert not (file.stat().st_mode & 0o077)
        service.run("restart")
        assert "running" in service.run("status") and service.run("status") != status
    finally:
        service.run("stop")
    assert "stopped" in service.run("status")
    with socket.create_server(("127.0.0.1", service.port)):
        pass


def test_foreign_listener_and_stale_owner_are_never_adopted_or_signalled(isolated):
    service = isolated
    service.run("status")
    (service.root / "owner").write_text(f"{os.getpid()} stale")
    with socket.create_server(("127.0.0.1", service.port)) as other:
        with pytest.raises(RuntimeError, match="in use"):
            service.run("start")
        assert "stopped" in service.run("stop")
        assert other.getsockname()[1] == service.port


def test_stale_or_unhealthy_daemon_never_falls_back_to_a_second_server(isolated, monkeypatch):
    service = isolated
    monkeypatch.setattr(service, "_owner", lambda: (123, "nonce"))
    monkeypatch.setattr(service, "_health", lambda nonce: None)
    assert "unhealthy" in service.run("status")
    with pytest.raises(RuntimeError, match="restart"):
        service.run("start")
    monkeypatch.setattr(service, "_health", lambda nonce: {"stale": True})
    with pytest.raises(RuntimeError, match="restart"):
        service.run("start")


def test_log_tail_bounded_and_no_symlink_following(isolated, tmp_path):
    service = isolated
    service.run("status")
    log = service.root / "server.log"
    log.write_text("discard\n" + "line\n" * 150 + "tail\n")
    assert service.run("logs").endswith("tail\n")
    assert "discard" not in service.run("logs")
    log.unlink()
    other = tmp_path / "other"
    other.write_text("unrelated")
    log.symlink_to(other)
    with pytest.raises(OSError):
        service.run("logs")
    with pytest.raises(OSError):
        service.run("start")
    assert other.read_text() == "unrelated"


def test_incomplete_start_never_samples_half_written_owner(isolated, monkeypatch):
    """The controller must not race the child's owner lock while it's booting."""
    from unittest.mock import Mock

    service = isolated
    child = Mock(pid=789)
    child.poll.return_value = None
    launcher = Mock(return_value=child)
    monkeypatch.setattr(daemon.subprocess, "Popen", launcher)
    state = {"ready": False}

    def owner():
        if not launcher.called:
            return None
        assert state["ready"], "read owner during startup"
        return child.pid, launcher.call_args.kwargs["env"]["SMITH_SERVER_NONCE"]

    def health(nonce):
        assert nonce == launcher.call_args.kwargs["env"]["SMITH_SERVER_NONCE"]
        state["ready"] = True
        return {"stale": True}

    monkeypatch.setattr(service, "_owner", owner)
    monkeypatch.setattr(service, "_health", health)
    with pytest.raises(RuntimeError, match="stale"):
        service.run("start")
    child.terminate.assert_called_once()
    child.wait.assert_called_once()


def test_worker_failure_is_not_success_and_does_not_leave_a_listener(isolated, monkeypatch):
    from unittest.mock import Mock

    child = Mock()
    child.poll.return_value = 1
    monkeypatch.setattr(daemon.subprocess, "Popen", Mock(return_value=child))
    with pytest.raises(RuntimeError, match="logs"):
        isolated.run("start")
    child.terminate.assert_not_called()
    assert "stopped" in isolated.run("status")
    with socket.create_server(("127.0.0.1", isolated.port)):
        pass


def test_worker_accepts_shutdown_without_polling_or_pid_signals(isolated, monkeypatch):
    import asyncio
    import time
    import uvicorn

    nonce = "a" * 32
    monkeypatch.setenv("SMITH_SERVER_NONCE", nonce)

    async def serve(self, sockets):
        assert sockets[0].getsockname() == ("127.0.0.1", isolated.port)
        assert isolated._owner() == (os.getpid(), nonce)
        from app.main import app, lifespan
        assert self.config.app is app
        async with lifespan(app):
            self.started = True
            await asyncio.wait_for(app.state.daemon_startup.ready.wait(), 5)
            with (isolated.root / "stop").open("wb", buffering=0) as pipe:
                pipe.write(daemon._STOP_FRAME.pack(bytes(16), time.monotonic() + 5))
                await asyncio.sleep(0.01)
                assert not self.should_exit
                pipe.write(daemon._STOP_FRAME.pack(bytes.fromhex(nonce), time.monotonic() + 5))
                await asyncio.sleep(0.01)
                assert self.should_exit

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    for _ in range(2):
        controller, worker = socket.socketpair()
        with isolated._listen() as sock, controller, worker:
            controller.settimeout(2)
            controller.sendall(b"1")
            daemon.main(["_serve", str(os.dup(sock.fileno())), str(worker.detach()), str(time.monotonic() + 10)])
            assert controller.recv(1) == b"1"
        assert isolated._owner() is None


def test_health_rejects_wrong_launch_or_invalid_reply(isolated, monkeypatch):
    from unittest.mock import Mock

    response = Mock(status=200)
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(daemon.http.client, "HTTPConnection", Mock(return_value=connection))
    for payload in (b'not json', b'{}', b'{"status":"ok","nonce":"another","stale":false}'):
        response.read.return_value = payload
        assert isolated._health("this-launch") is None
    connection.request.side_effect = ConnectionRefusedError()
    assert isolated._health("this-launch") is None


def test_management_survives_missing_assets_and_ignores_python_environment(isolated, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    def control(action):
        return subprocess.run(
            [sys.executable, '-I', '-S', str(Path(daemon.__file__).resolve()), action],
            cwd=isolated.root, capture_output=True, text=True, timeout=6,
        )

    isolated.run('start')
    try:
        monkeypatch.setenv('AGENT_SMITH_PROJECT_ROOT', str(isolated.root / 'missing'))
        monkeypatch.setenv('PYTHONPATH', str(isolated.root))
        # No uv, installed Python packages or valid project root required. The
        # CLI's health probe uses the fixed port; identity comes from the lock.
        for action in ('status', 'logs'):
            result = control(action)
            assert result.returncode == 0, result.stderr
        identity = control('_identity')
        assert identity.returncode == 0, identity.stderr
        assert identity.stdout.strip() == isolated._owner()[1]
        assert control('stop').returncode == 0
        assert isolated._owner() is None
        assert control('_identity').returncode != 0
    finally:
        isolated.run('stop')


def test_owner_replaced_does_not_report_stop_success_or_signal_a_worker(isolated):
    isolated.run('start')
    owner = isolated.root / 'owner'
    original = isolated.root / 'before'
    try:
        pid, nonce = isolated._owner()
        owner.rename(original)
        owner.write_text(f'{pid} {nonce}')  # same bytes, different inode
        for action in ('status', 'stop', 'restart', 'start', '_identity'):
            with pytest.raises(RuntimeError, match='unmanaged'):
                isolated.run(action)
        assert isolated._health(nonce)
    finally:
        if original.exists():
            original.replace(owner)
        isolated.run('stop')


def test_readers_do_not_queue_behind_restart_and_writer_wait_is_bounded(isolated, monkeypatch):
    import fcntl
    from concurrent.futures import wait

    monkeypatch.setattr(daemon, '_COMMAND_LOCK_TIMEOUT', 0.1, raising=False)
    with ThreadPoolExecutor(max_workers=3) as pool:
        with isolated._file('command.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            logs, status, stop = [pool.submit(isolated.run, cmd) for cmd in ('logs', 'status', 'stop')]
            assert not wait([logs, status, stop], timeout=2).not_done
            assert logs.result() == ''
            assert 'progress' in status.result()
            with pytest.raises(RuntimeError, match='busy'):
                stop.result()


def test_timed_out_restart_must_not_kill_a_worker_when_it_resumes(isolated, monkeypatch):
    import signal
    import subprocess
    import sys
    import time
    import uuid
    from pathlib import Path

    nonce = uuid.uuid4().hex
    controller, handoff = socket.socketpair()
    with isolated._listen() as listener, handoff:
        worker = subprocess.Popen(
            [sys.executable, '-Es', '-m', 'app.daemon', '_serve', str(listener.fileno()), str(handoff.fileno()), str(time.monotonic() + 30)],
            pass_fds=(listener.fileno(), handoff.fileno()), cwd=Path(daemon.__file__).resolve().parents[1],
            env={**os.environ, 'SMITH_SERVER_NONCE': nonce},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    try:
        with controller:
            assert any(isolated._health(nonce) for _ in range(12))
            controller.settimeout(3)
            controller.sendall(b"1")
            assert controller.recv(1) == b"1"
        worker.send_signal(signal.SIGSTOP)
        _, status = os.waitpid(worker.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status)
        with monkeypatch.context() as short:
            short.setattr(daemon, '_STOP_TIMEOUT', 0.3, raising=False)
            with pytest.raises(RuntimeError, match='timed out'):
                isolated.run('restart')
        worker.send_signal(signal.SIGCONT)
        # Allow the loop to read the pending request and run Uvicorn's next tick.
        time.sleep(0.6)
        assert worker.poll() is None and isolated._health(nonce), 'expired stop was applied late'
        assert 'stopped' in isolated.run('stop')
        assert worker.wait(timeout=5) == 0
    finally:
        if worker.poll() is None:
            worker.send_signal(signal.SIGCONT)
            worker.terminate()
            worker.wait(timeout=8)


def test_log_rolls_during_output_and_bounds_bytes_even_without_newlines(isolated):
    from app.infrastructure.daemon_log import write_rotating

    block = b'1' * 237
    chunks = [block] * 19 + [b'finished\n']
    write_rotating(isolated.root, isolated._file, chunks, max_bytes=320, files=3)
    files = sorted(isolated.root.glob('server.log*'))
    assert [p.name for p in files] == ['server.log', 'server.log.1', 'server.log.2']
    assert all(p.stat().st_size <= 320 and stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
    kept = b''.join(p.read_bytes() for p in reversed(files))
    assert b''.join(chunks).endswith(kept)
    assert isolated.run('logs').endswith('finished\n')


def test_existing_oversized_log_is_bounded_and_rotation_does_not_follow_symlinks(isolated):
    from app.infrastructure.daemon_log import write_rotating

    other = isolated.root.parent / 'unrelated'
    other.write_text('original')
    (isolated.root / 'server.log.1').symlink_to(other)
    with isolated._file('server.log') as log:
        log.write(b'before' * 250)
    write_rotating(isolated.root, isolated._file, [b'after'], max_bytes=64, files=2)
    assert other.read_text() == 'original'
    assert isolated.run('logs').endswith('after')
    assert all(p.stat().st_size <= 64 for p in isolated.root.glob('server.log*'))


def test_moved_control_directory_never_proves_a_live_daemon_stopped(isolated):
    """An empty replacement directory defeats a lock on the old directory itself."""
    isolated.run("start")
    before = isolated.root.with_name("original-control")
    try:
        _, nonce = isolated._owner()
        isolated.root.rename(before)
        replacement = daemon.Daemon(isolated.port)
        for action in ("status", "stop", "start", "restart", "_identity"):
            with pytest.raises(RuntimeError, match="unmanaged"):
                replacement.run(action)
        assert isolated._health(nonce)
    finally:
        if before.exists():
            if isolated.root.exists():
                isolated.root.rename(isolated.root.with_name("replacement-control"))
            before.rename(isolated.root)
        isolated.run("stop")


def test_changed_owner_during_shutdown_is_not_success(isolated, monkeypatch):
    owners = iter([(101, "a" * 32), (102, "b" * 32)])
    monkeypatch.setattr(isolated, "_owner", lambda: next(owners))
    pipe = isolated.root / "stop"
    os.mkfifo(pipe, 0o600)
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(RuntimeError, match="identity changed"):
            isolated.run("stop")
    finally:
        os.close(reader)


def test_separate_launcher_processes_share_one_worker(isolated):
    import subprocess
    import sys
    from pathlib import Path

    # Use distinct interpreters, not threads sharing one address space. Each
    # launcher exits after its handshake; neither is the long-lived worker.
    code = (
        "import sys; from app.daemon import Daemon; "
        "sys.stdin.read(1); print(Daemon(int(sys.argv[1])).run('start'))"
    )
    launchers = []
    try:
        for _ in range(2):
            launchers.append(subprocess.Popen(
                [sys.executable, "-Es", "-c", code, str(isolated.port)],
                cwd=Path(daemon.__file__).resolve().parents[1],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        for process in launchers:
            process.stdin.write("x")
            process.stdin.flush()
        replies = [process.communicate(timeout=45) for process in launchers]
        assert all(process.returncode == 0 for process in launchers), replies
        assert sum("already running" in out for out, _ in replies) == 1
        pid, nonce = isolated._owner()
        assert all(f"pid {pid}," in out for out, _ in replies)
        assert isolated._health(nonce)
    finally:
        for process in launchers:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
        isolated.run("stop")


def test_worker_boot_failure_records_a_useful_message_before_stderr_is_restored(isolated):
    # A regular file is not a control channel. It must be preserved, and the
    # diagnosis must reach the log the launcher tells the operator to inspect.
    wrong_type = isolated.root / "stop"
    wrong_type.write_bytes(b"keep")
    with pytest.raises(RuntimeError, match="check smith daemon logs"):
        isolated.run("start")
    assert "Invalid Smith shutdown pipe" in isolated.run("logs")
    assert wrong_type.read_bytes() == b"keep"
    assert "stopped" in isolated.run("status")


def test_log_output_recovers_after_transient_io_failure(isolated):
    from app.infrastructure.daemon_log import drain_output

    now = 0.0
    attempts = []

    def open_log(name):
        attempts.append(now)
        if len(attempts) == 1:
            raise OSError("temporary storage failure")
        return isolated._file(name)

    def chunks():
        nonlocal now
        yield b"unavailable\n"
        now = 0.1
        for _ in range(100):
            yield b"busy\n"
        now = 2.0
        yield b"after recovery\n"
        yield b"still working\n"

    drain_output(isolated.root, open_log, chunks(), clock=lambda: now)
    assert attempts == [0.0, 2.0]
    result = isolated.run("logs")
    assert "lost" in result
    assert result.endswith("after recovery\nstill working\n")


def test_open_failure_does_not_leak_a_file_descriptor(isolated, monkeypatch):
    rejected = []

    def reject_mode(fd, mode):
        rejected.append(fd)
        raise PermissionError("cannot restrict file")

    monkeypatch.setattr(os, "fchmod", reject_mode)
    with pytest.raises(PermissionError):
        isolated.run("logs")
    with pytest.raises(OSError):
        os.fstat(rejected[0])


def test_launcher_lost_before_confirm_does_not_leave_a_resident_worker(isolated):
    """Drop the actual controller after the worker answers, before ownership transfer."""
    import subprocess
    import sys
    import time
    from pathlib import Path

    controller = '''
import os, sys
from app.daemon import Daemon
class Interrupted(Daemon):
    def _health(self, nonce):
        if super()._health(nonce):
            os._exit(73)  # no finally, like an abrupt controller failure
        return None
Interrupted(int(sys.argv[1])).run('start')
'''
    try:
        result = subprocess.run(
            [sys.executable, "-Es", "-c", controller, str(isolated.port)],
            cwd=Path(daemon.__file__).resolve().parents[1], timeout=40, capture_output=True,
        )
        assert result.returncode == 73, result.stderr
        deadline = time.monotonic() + 4
        while isolated._owner() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert isolated._owner() is None, "unconfirmed worker survived its launcher"
        with socket.create_server(("127.0.0.1", isolated.port)):
            pass
    finally:
        isolated.run("stop")


def test_relaunch_after_abrupt_worker_exit_recovers_only_interrupted_runs(isolated, monkeypatch):
    import subprocess
    from uuid import uuid4
    from engine.execution import RunStateStore, RunStatus

    children = []
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(daemon.subprocess, "Popen", launch)
    try:
        isolated.run("start")
        worker, = children
        pid, nonce = isolated._owner()
        assert worker.pid == pid and isolated._health(nonce)
        store = RunStateStore(config.PATHS.agent_dir)
        live, done = uuid4().hex, uuid4().hex
        for run_id in (live, done):
            store.create(run_id, agent_id="smith")
            store.transition(run_id, RunStatus.RUNNING)
        store.transition(done, RunStatus.COMPLETED)
        worker.kill()  # only this test's own direct child, never a stored PID
        worker.wait(timeout=5)
        assert "stopped" in isolated.run("status")
        assert "started" in isolated.run("start")
        new_pid, new_nonce = isolated._owner()
        assert new_pid == children[-1].pid and new_nonce != nonce
        assert store.get(live).reason == "server_restarted"
        assert store.get(done).status == RunStatus.COMPLETED
        assert "already running" in isolated.run("start")
        assert len(children) == 2
    finally:
        try:
            isolated.run("stop")
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=6)


def test_provisional_worker_only_serves_probes_and_abort_releases_port(isolated):
    from http.client import HTTPConnection

    # A previous install may already have a token; probes must not create it.
    with (isolated.root.parent / "auth_token").open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write("synthetic-test-token")

    def reject(nonce):
        health = isolated._health(nonce)
        assert health and health["status"] == "starting"
        token = (isolated.root.parent / "auth_token").read_text().strip()
        conn = HTTPConnection("127.0.0.1", isolated.port, timeout=3)
        try:
            conn.request("GET", "/openapi.json")
            schema = conn.getresponse()
            assert schema.status == 200
            schema.read()
            conn.request("GET", "/api/agent", headers={"Authorization": f"Bearer {token}"})
            assert conn.getresponse().status == 503
        finally:
            conn.close()
        raise RuntimeError("client rejected provisional worker")

    try:
        with pytest.raises(RuntimeError, match="client rejected"):
            isolated.run("start", confirm=reject)
        assert isolated._owner() is None
        with isolated._listen():
            pass
        assert "started" in isolated.run("start")
        owner = isolated._owner()
        assert "already running" in isolated.run("start", confirm=reject)
        assert isolated._owner() == owner
        assert isolated._health(owner[1])["status"] == "ok"
    finally:
        isolated.run("stop")


def test_shell_control_protocol_requires_an_explicit_positive_reply(monkeypatch, capsys):
    import sys

    for reply in (b"", b"0", b"1", None):
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as sink:
            monkeypatch.setattr(sys, "stdin", source)
            monkeypatch.setattr(daemon, "_CONFIRM_TIMEOUT", 0.02)
            if reply is not None:
                sink.write(reply)
                sink.close()
            if reply == b"1":
                daemon._confirm_shell("a" * 32)
            else:
                with pytest.raises(RuntimeError, match="did not confirm"):
                    daemon._confirm_shell("a" * 32)
            assert capsys.readouterr().out.strip() == "SMITH_READY " + "a" * 32


def test_stop_while_shell_is_deciding_cannot_enqueue_a_late_shutdown(isolated, monkeypatch):
    from threading import Event

    waiting, proceed = Event(), Event()

    def confirm(nonce):
        assert isolated._health(nonce)["status"] == "starting"
        waiting.set()
        assert proceed.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            starting = pool.submit(isolated.run, "start", confirm=confirm)
            try:
                assert waiting.wait(15)
                assert "progress" in isolated.run("status")
                with monkeypatch.context() as short:
                    short.setattr(daemon, "_COMMAND_LOCK_TIMEOUT", 0.1)
                    with pytest.raises(RuntimeError, match="busy"):
                        isolated.run("stop")
            finally:
                proceed.set()
            assert "started" in starting.result(timeout=20)
            assert "running" in isolated.run("status")
            assert "already running" in isolated.run("start")
        finally:
            isolated.run("stop")


def test_shell_confirmation_expiring_during_select(monkeypatch, capsys):
    """A paused controller can resume with a readable but expired reply."""
    import sys
    from types import SimpleNamespace

    now = 100.0

    def delayed_select(readers, writers, errors, timeout):
        nonlocal now
        now += timeout + 1
        return readers, [], []

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
        writer.write(b"1")
        monkeypatch.setattr(sys, "stdin", reader)
        monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(daemon, "select", SimpleNamespace(select=delayed_select))
        with pytest.raises(RuntimeError, match="confirm"):
            daemon._confirm_shell("a" * 32)
        assert "SMITH_READY" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_handoff_does_not_commit_past_the_deadline(monkeypatch):
    """The event loop need not dispatch its timer before a queued I/O callback."""
    import asyncio
    from types import SimpleNamespace

    now = 100.0

    async def slow_prepare():
        nonlocal now
        now += daemon._START_TIMEOUT + daemon._CONFIRM_TIMEOUT + 1

    monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: now))
    gate = SimpleNamespace(prepare=slow_prepare, ready=asyncio.Event())
    server = SimpleNamespace(started=True, should_exit=False)
    controller, worker = socket.socketpair()
    with controller, worker:
        controller.settimeout(1)
        controller.sendall(b"1")
        await asyncio.wait_for(daemon._await_handoff(worker, gate, server, now + 10), 2)
        assert not gate.ready.is_set(), "expired activation was acknowledged"
        assert server.should_exit and controller.recv(1) == b""


def test_degraded_scheduler_is_not_reused_or_replaced(isolated, monkeypatch):
    from unittest.mock import Mock

    response = Mock(status=200)
    response.read.return_value = b'{"status":"degraded","scheduler":"failed","nonce":"ours","stale":false}'
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(daemon.http.client, "HTTPConnection", Mock(return_value=connection))
    monkeypatch.setattr(isolated, "_owner", lambda: (123, "ours"))
    launcher = Mock(side_effect=AssertionError("must not replace a live service"))
    monkeypatch.setattr(daemon.subprocess, "Popen", launcher)
    status = isolated.run("status")
    assert "degraded" in status and "scheduler" in status and "failed" in status
    with pytest.raises(RuntimeError, match="scheduler.*restart"):
        isolated.run("start")
    launcher.assert_not_called()
    assert isolated._health("different") is None


@pytest.mark.parametrize("reason", ["dispatch_overdue", "memory_overdue", "retrying", "memory_retrying"])
def test_progress_states_in_daemon_status(isolated, monkeypatch, reason):
    monkeypatch.setattr(isolated, "_owner", lambda: (123, "ours"))
    monkeypatch.setattr(isolated, "_health", lambda nonce: {"status": "degraded", "scheduler": reason, "stale": False})
    status = isolated.run("status")
    assert reason in status and "degraded" in status
