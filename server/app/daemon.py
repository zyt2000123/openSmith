"""Explicit, terminal-independent lifecycle around Smith's existing ASGI app.

Optional login registration uses a foreground worker under the user's service
manager. Both launch modes share the same profile lock and private stop FIFO.
"""
from __future__ import annotations

import asyncio
import errno
import fcntl
import http.client
import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

# Read-only diagnostics and stop run as an absolute script under python -I -S.
# Use only this installation and the stdlib, even if uv or the profile is broken.
if __name__ == "__main__" and not __package__:
    sys.path.extend(str(Path(__file__).resolve().parents[n]) for n in (1, 2))

from common.paths import PRIVATE_FILE_MODE, _ensure_private_dir, default_data_dir
from app.infrastructure.login_service import LoginService

_HOST = "127.0.0.1"
_PORT = 8140
_COMMAND_LOCK_TIMEOUT = 5.0
_STOP_TIMEOUT = 15.0
_START_TIMEOUT = 30.0
_CONFIRM_TIMEOUT = 10.0
# A single atomic FIFO write (< PIPE_BUF), scoped to this launch and deadline.
_STOP_FRAME = struct.Struct("!16sd")
_SERVER = Path(__file__).resolve().parents[1]


class Daemon:
    def __init__(self, port: int = _PORT):
        self.port = port
        self.root = default_data_dir() / "daemon"
        _ensure_private_dir(self.root.parent)
        _ensure_private_dir(self.root)
        info = self.root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError(f"Expected a private daemon directory (0700): {self.root}")
        self.login = LoginService(self.root)

    def _file(self, name: str) -> BinaryIO:
        return self._private_file(self.root / name)

    @staticmethod
    def _private_file(path: Path) -> BinaryIO:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_APPEND
        fd = os.open(path, flags, PRIVATE_FILE_MODE)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise RuntimeError(f"Unsafe daemon file: {path.name}")
            os.fchmod(fd, PRIVATE_FILE_MODE)
            return os.fdopen(fd, "a+b", buffering=0)
        except BaseException:
            os.close(fd)
            raise

    def _lease(self) -> BinaryIO:
        # This guard must NOT move with the control directory. It carries no
        # PID or authority to signal a process, just proof of a live worker.
        return self._private_file(self.root.parent / ".daemon.lease")

    def run(
        self, action: str, *, confirm: Callable[[str], None] | None = None,
        verifier: tuple[str, str] | None = None,
    ) -> str:
        # A slow startup/shutdown is exactly when diagnostics must be available.
        if action == "logs":
            with self._file("server.log") as log:
                log.seek(max(0, log.tell() - 65536))
                return b"".join(log.read(65536).splitlines(keepends=True)[-100:]).decode(errors="replace")
        with self._file("command.lock") as lock:
            if action in ("status", "_identity"):
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if action == "status":
                        return "Smith daemon lifecycle change in progress."
                    raise RuntimeError("Smith daemon busy; retry reconnect.") from None
                if action == "_identity":
                    owner = self._owner()
                    if not owner:
                        raise RuntimeError("No active Smith daemon identity; run smith daemon start.")
                    return owner[1]
                state, detail = self._status()
                return f"Smith daemon {state}{detail}. {self._login_status(state)}"

            deadline = time.monotonic() + _COMMAND_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Smith daemon busy; another command is in progress.") from None
                    time.sleep(0.05)
            try:
                managed = self.login.installed()
            except (OSError, RuntimeError) as exc:
                if action != "stop":
                    raise RuntimeError(
                        f"{exc} Login registration left untouched. Check smith daemon status "
                        f"and retry smith daemon {action} after restoring the original files."
                    ) from exc
                # A changed registration is not authority over a service
                # manager. The local worker can still honor its private FIFO.
                hint = f"Login configuration left untouched: {exc} Restore it and retry smith daemon stop."
                try:
                    self._stop()
                except (OSError, RuntimeError) as error:
                    raise RuntimeError(f"{error}. {hint}") from error
                return f"Smith daemon stopped. {hint}"
            if action == "disable" and not managed:
                return "Smith login and crash recovery already disabled."
            if action in ("stop", "restart", "disable"):
                try:
                    self._stop()
                    if managed:
                        self.login.pause()
                    if action == "disable":
                        self.login.unregister()
                        return "Smith login and crash recovery disabled. Daemon stopped."
                except (OSError, RuntimeError) as exc:
                    if not managed:
                        raise
                    raise RuntimeError(
                        f"{exc}. Login registration may remain and the manager may retry. "
                        f"Check smith daemon status and retry smith daemon {action}."
                    ) from exc
                if action == "stop":
                    return "Smith daemon stopped." + (" Login registration retained." if managed else "")
            if action == "enable":
                if verifier is None:
                    raise ValueError("Use smith daemon enable to register a login service.")
                if managed and self.login.definition(*verifier) != self.login.path.read_bytes():
                    raise RuntimeError("Another installation is registered. Run smith daemon disable first.")
                if not managed:
                    if self._owner():
                        raise RuntimeError("Run smith daemon stop before switching to login management.")
                    # Detect a temporary server or foreign listener before registration.
                    self._listen().close()
                    self.login.register(verifier)
                result = self._start_managed(fresh=not managed, enable=True)
                return f"Smith login and crash recovery enabled. {result}"
            if action in ("start", "restart"):
                if managed:
                    return self._start_managed(fresh=False)
                return self._start(confirm)
            raise ValueError(f"Unknown daemon action: {action}")

    def _login_status(self, state: str) -> str:
        try:
            if not self.login.installed():
                return "Login registration absent. Login and crash recovery disabled."
        except (OSError, RuntimeError) as exc:
            return f"Login registration unknown ({exc})."
        try:
            policy = self.login.enablement()
        except (OSError, RuntimeError) as exc:
            policy = f"unknown ({exc})"
        try:
            activation = self.login.activation()
        except (OSError, RuntimeError) as exc:
            activation = f"unknown ({exc})"
        detail = f"Login files registered. Login: {policy}. Service manager: {activation}."
        if state == "stopped" and self.login.may_retry(activation):
            detail += " The service manager may retry. Run smith daemon stop to cancel retries."
        return detail

    def _start_managed(self, *, fresh: bool, enable: bool = False) -> str:
        # A new registration has already passed the owner and port checks.
        state, detail = ("stopped", "") if fresh else self._status()
        if state not in ("running", "starting", "stopped"):
            raise RuntimeError(f"Smith daemon {state}{detail}; check smith daemon logs.")
        # A loaded manager may be importing Python or waiting for its next
        # retry. Observing such a launch grants no authority to roll it back.
        launch = state == "stopped" and (fresh or not self.login.may_retry(self.login.activation()))
        if launch and not fresh:
            self._listen().close()
        requested = repaired = False
        try:
            if fresh:
                self.login.reload()
            if enable and self.login.enablement() != "enabled":
                repaired = True
                self.login.set_enabled(True)
            if state == "running":
                return f"Smith daemon already running{detail}."
            if launch:
                requested = True  # A timed-out manager command can still have taken effect.
                self.login.start()
            return self._wait_for_login()
        except BaseException as exc:
            self.login.rollback(exc, fresh=fresh, requested=requested, repaired=repaired)
            if not launch and state != "running":
                raise RuntimeError(
                    f"{exc}. The manager may retry. Run smith daemon stop to cancel retries."
                ) from exc
            raise

    def _wait_for_login(self) -> str:
        # The user service may still be importing Python or verifying OpenAPI.
        deadline = time.monotonic() + _START_TIMEOUT + _CONFIRM_TIMEOUT
        while time.monotonic() < deadline:
            try:
                state, detail = self._status()
            except RuntimeError:
                # The owner lock is acquired just before its record is written.
                state = "starting"
            if state == "running":
                return f"Smith daemon started{detail}."
            if state in ("degraded", "stale"):
                raise RuntimeError(f"Smith daemon {state}{detail}; check smith daemon logs.")
            time.sleep(0.1)
        raise RuntimeError("Smith login service failed to become ready; check smith daemon logs.")

    def _owner(self) -> tuple[int, str] | None:
        with self._file("owner") as owner:
            try:
                fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                owner.seek(0)
                try:
                    pid, nonce = owner.read(128).decode("ascii").split()
                    if int(pid) <= 0 or uuid.UUID(hex=nonce).hex != nonce:
                        raise ValueError
                    return int(pid), nonce
                except ValueError:
                    raise RuntimeError("Smith daemon unmanaged: invalid live owner record.") from None
            # An unlocked owner can be a fresh inode after a rename, even
            # when the entire control directory was replaced. Fail closed.
            with self._lease() as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError(
                        "Smith daemon unmanaged: live worker with missing control records. "
                        "Restore its original control directory before retrying."
                    ) from None
            return None

    def _health(self, nonce: str) -> dict | None:
        conn = http.client.HTTPConnection(_HOST, self.port, timeout=1)
        try:
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            body = json.loads(response.read(4096))
            if (
                response.status == 200 and isinstance(body, dict) and body.get("status") in ("starting", "ok", "degraded", "stopping")
                and body.get("nonce") == nonce and isinstance(body.get("stale"), bool)
            ):
                return body
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            conn.close()
        return None

    def _status(self) -> tuple[str, str]:
        owner = self._owner()
        if owner is None:
            return "stopped", ""
        pid, nonce = owner
        health = self._health(nonce)
        detail = f" (pid {pid}, http://{_HOST}:{self.port})"
        if not health:
            return "unhealthy", detail
        state = health.get("status")
        if state in ("starting", "stopping"):
            return state, detail
        if state == "degraded":
            reason = health.get("scheduler")
            if reason not in (
                "failed", "exited", "cancelled", "dispatch_overdue",
                "memory_overdue", "retrying", "memory_retrying",
            ):
                reason = "unavailable"
            return "degraded", f": scheduler {reason}{detail}"
        return ("stale" if health["stale"] else "running"), detail

    def _listen(self) -> socket.socket:
        # Bind BEFORE FastAPI startup, which starts the scheduler and recovers
        # interrupted runs. A shell-owned server is never ours to take over.
        try:
            return socket.create_server((_HOST, self.port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            raise RuntimeError(
                f"Port {self.port} is in use. Exit the temporary Smith shell or stop the other server first."
            ) from exc

    def _start(self, confirm: Callable[[str], None] | None) -> str:
        state, detail = self._status()
        if state == "running":
            return f"Smith daemon already running{detail}."
        if state != "stopped":
            raise RuntimeError(f"Smith daemon {state}{detail}; run smith daemon restart.")
        # The worker gets exactly one end. Losing the launcher, even without
        # finally blocks, produces EOF instead of leaving an orphan scheduler.
        controller, worker = socket.socketpair()
        with controller, worker:
            return self._launch(controller, worker, confirm)

    def _launch(
        self, controller: socket.socket, worker: socket.socket, confirm: Callable[[str], None] | None,
    ) -> str:
        nonce = uuid.uuid4().hex
        # Both processes use the same host monotonic clock. Spawning and
        # importing the worker must not give it a fresh confirmation budget.
        probe_deadline = time.monotonic() + _START_TIMEOUT
        deadline = probe_deadline + _CONFIRM_TIMEOUT
        with self._listen() as listener, self._file("server.log"):
            child = subprocess.Popen(
                [sys.executable, "-Es", "-m", "app.daemon", "_serve",
                 str(listener.fileno()), str(worker.fileno()), str(deadline)],
                cwd=_SERVER, pass_fds=(listener.fileno(), worker.fileno()), start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "SMITH_SERVER_NONCE": nonce},
            )
        try:
            worker.close()
            while time.monotonic() < probe_deadline and child.poll() is None:
                # The lock record is complete by the time health answers.
                health = self._health(nonce)
                if time.monotonic() >= probe_deadline:
                    break
                if health and self._owner() == (child.pid, nonce):
                    if health["stale"]:
                        raise RuntimeError("Smith server code became stale during startup; retry start.")
                    if health.get("status") != "starting":
                        raise RuntimeError("Unexpected Smith startup state; check smith daemon logs.")
                    if confirm is not None:
                        confirm(nonce)
                    # The reply now covers actual initialization, including
                    # migration and run recovery. Preserve the launch budget.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError("Smith startup confirmation expired.")
                    controller.settimeout(remaining)
                    controller.sendall(b"1")
                    if controller.recv(1) != b"1":
                        raise RuntimeError("Smith initialization failed; check smith daemon logs.")
                    return f"Smith daemon started (pid {child.pid}, http://{_HOST}:{self.port})."
                time.sleep(0.1)
            raise RuntimeError("Smith daemon failed to start; check smith daemon logs.")
        except BaseException:
            controller.close()
            # Only our direct, unreaped child, never a PID loaded from disk.
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)
            raise

    def _stop(self) -> None:
        owner = self._owner()
        if not owner:
            return
        deadline = time.monotonic() + _STOP_TIMEOUT
        fd = os.open(self.root / "stop", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                raise RuntimeError("Invalid Smith shutdown pipe")
            os.write(fd, _STOP_FRAME.pack(bytes.fromhex(owner[1]), deadline))
        finally:
            os.close(fd)
        while (current := self._owner()) is not None:
            if current != owner:
                raise RuntimeError("Smith daemon identity changed during shutdown; check status before retrying.")
            if time.monotonic() > deadline:
                raise RuntimeError("Smith daemon shutdown timed out; check status and logs. No replacement was started.")
            time.sleep(0.1)

    def serve(
        self, listener: socket.socket, handoff: socket.socket | None, deadline: float,
        verifier: tuple[str, str] | None = None,
    ) -> None:
        import uvicorn

        nonce = os.environ["SMITH_SERVER_NONCE"]
        # Release the independent lease before the owner, so a normal exit
        # cannot be confused with loss of the control directory.
        with self._file("owner") as owner, self._lease() as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner.truncate(0)
            owner.write(f"{os.getpid()} {nonce}".encode())
            pipe = self.root / "stop"
            try:
                os.mkfifo(pipe, PRIVATE_FILE_MODE)
            except FileExistsError:
                if not stat.S_ISFIFO(pipe.lstat().st_mode):
                    raise RuntimeError("Invalid Smith shutdown pipe") from None
            fd = os.open(pipe, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                from app.main import DaemonStartup, app

                server = uvicorn.Server(uvicorn.Config(
                    app, host=_HOST, port=self.port, access_log=False,
                    lifespan="on", timeout_graceful_shutdown=10,
                ))

                async def run() -> None:
                    def shutdown() -> None:
                        frame = os.read(fd, _STOP_FRAME.size)
                        if len(frame) != _STOP_FRAME.size:
                            return
                        target, deadline = _STOP_FRAME.unpack(frame)
                        if target.hex() == nonce and time.monotonic() < deadline:
                            server.should_exit = True

                    loop = asyncio.get_running_loop()
                    gate = app.state.daemon_startup = DaemonStartup()
                    if verifier is not None:
                        startup = _verify_login(verifier, nonce, gate, server, deadline)
                    else:
                        assert handoff is not None
                        startup = _await_handoff(handoff, gate, server, deadline)
                    guard = asyncio.create_task(startup)
                    loop.add_reader(fd, shutdown)
                    try:
                        await server.serve(sockets=[listener])
                    finally:
                        loop.remove_reader(fd)
                        guard.cancel()
                        await asyncio.gather(guard, return_exceptions=True)
                        del app.state.daemon_startup
                    if verifier is not None and not gate.ready.is_set():
                        raise RuntimeError("Login service startup was not confirmed.")

                asyncio.run(run())
                if not server.started:
                    raise RuntimeError("Smith startup failed")
            finally:
                os.close(fd)


async def _verify_login(verifier, nonce: str, gate, server, deadline: float) -> None:
    """The manager owns this process. A short-lived shell probe replaces stdin consent."""
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            while not server.started:
                if server.should_exit:
                    return
                await asyncio.sleep(0.05)
            child = await asyncio.create_subprocess_exec(
                *verifier, nonce, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            )
            try:
                receipt, _ = await child.communicate()
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            if child.returncode or receipt != f"SMITH_VERIFIED {nonce}\n".encode():
                raise RuntimeError("Smith shell rejected the login service.")
            if server.should_exit or time.monotonic() >= deadline:
                return
            await gate.prepare()
            if not server.should_exit and time.monotonic() < deadline:
                gate.ready.set()
    except Exception as exc:
        print(f"Smith login startup failed ({type(exc).__name__}): {exc}", file=sys.stderr)
    finally:
        if not gate.ready.is_set():
            server.should_exit = True


async def _await_handoff(handoff: socket.socket, gate, server, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    handoff.setblocking(False)
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            if await loop.sock_recv(handoff, 1) != b"1" or server.should_exit or not server.started:
                return
            # A ready socket can run before an overdue timer callback.
            if time.monotonic() >= deadline:
                raise TimeoutError("startup consent expired")
            # Consent is the only request byte. EOF (or unexpected extra
            # input) while preparing must abort, not wait for the final ACK.
            preparing = asyncio.create_task(gate.prepare())
            disconnected = asyncio.create_task(loop.sock_recv(handoff, 1))
            try:
                await asyncio.wait((preparing, disconnected), return_when=asyncio.FIRST_COMPLETED)
                if disconnected.done() or server.should_exit:
                    return
                await preparing  # propagate initialization failures
            finally:
                disconnected.cancel()
                preparing.cancel()
                await asyncio.gather(preparing, disconnected, return_exceptions=True)
            if server.should_exit:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("startup expired during initialization")
            await loop.sock_sendall(handoff, b"1")
            gate.ready.set()
    except Exception as exc:
        print(f"Smith initialization failed ({type(exc).__name__}): {exc}", file=sys.stderr)
    finally:
        handoff.close()
        if not gate.ready.is_set():
            server.should_exit = True
            print("Smith startup not confirmed; abandoning worker.", file=sys.stderr)


def _confirm_shell(nonce: str) -> None:
    # Private pipes, no new HTTP control route. The shell checks its own API
    # contract before the worker is allowed to take responsibility for jobs.
    deadline = time.monotonic() + _CONFIRM_TIMEOUT
    print(f"SMITH_READY {nonce}", flush=True)
    readable, _, _ = select.select([sys.stdin], [], [], max(0, deadline - time.monotonic()))
    if not readable or os.read(sys.stdin.fileno(), 1) != b"1" or time.monotonic() >= deadline:
        raise RuntimeError("Shell did not confirm Smith startup.")


def main(args: list[str]) -> None:
    if len(args) == 3 and args[0] == "enable":
        print(Daemon().run("enable", verifier=(args[1], args[2])))
    elif len(args) == 3 and args[0] == "_managed":
        from app.infrastructure.daemon_log import capture_output

        worker = Daemon()
        verifier = (args[1], args[2])
        # A removed or replaced registration must never relaunch an old checkout.
        if not worker.login.installed() or worker.login.definition(*verifier) != worker.login.path.read_bytes():
            return
        os.environ["SMITH_SERVER_NONCE"] = uuid.uuid4().hex
        with capture_output(worker.root, worker._file):
            try:
                with worker._listen() as listener:
                    deadline = time.monotonic() + _START_TIMEOUT + _CONFIRM_TIMEOUT
                    worker.serve(listener, None, deadline, verifier)
            except Exception as exc:
                print(f"Smith login service failed ({type(exc).__name__}): {exc}", file=sys.stderr)
                raise
    elif len(args) == 4 and args[0] == "_serve":
        with socket.socket(fileno=int(args[1])) as listener, socket.socket(fileno=int(args[2])) as handoff:
            from app.infrastructure.daemon_log import capture_output

            worker = Daemon(listener.getsockname()[1])
            with capture_output(worker.root, worker._file):
                try:
                    worker.serve(listener, handoff, float(args[3]))
                except Exception as exc:
                    # Outside the capture scope stderr is already /dev/null.
                    print(f"Smith daemon failed ({type(exc).__name__}): {exc}", file=sys.stderr)
                    raise
    elif len(args) == 2 and args[0] in ("start", "restart") and args[1] == "--confirm":
        print(Daemon().run(args[0], confirm=_confirm_shell))
    elif len(args) == 1:
        print(Daemon().run(args[0]), end="" if args[0] == "logs" else "\n")
    else:
        raise ValueError("Usage: smith daemon [start|stop|restart|status|logs|enable|disable]")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"Smith daemon: {exc}")
