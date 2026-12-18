"""Offline macOS/Linux acceptance test for the built Smith CLI.

Run `uv sync` in server/ and `npm run build` in shell/ first. Then run
`python3 shell/scripts/test-daemon.py` with the default port (8140) free.
"""

import fcntl
import http.client
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import struct
import subprocess
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parents[2]
CLI = ["node", str(ROOT / "shell/bin/smith.js")]
ADDRESS = ("127.0.0.1", 8140)


def require_free_port():
    try:
        with socket.create_server(ADDRESS):
            pass
    except OSError as exc:
        raise SystemExit(f"Cannot bind {ADDRESS}. Leaving existing services alone. {exc}") from exc


def healthy_nonce():
    connection = http.client.HTTPConnection(*ADDRESS, timeout=3)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        report = json.loads(response.read())
        assert response.status == 200 and report["status"] == "ok", report
        assert report["scheduler"] == "running" and report["nonce"], report
        return report["nonce"]
    finally:
        connection.close()


def close_terminal(env, *args):
    """Wait for Ink to connect, then simulate the terminal sending a hangup."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 48, 120, 0, 0))
        shell = subprocess.Popen(
            [*CLI, *args], env=env, cwd=env["HOME"], start_new_session=True,
            stdin=slave, stdout=slave, stderr=slave,
        )
        try:
            output = b""
            deadline = time.monotonic() + 45
            while b"SMITH SETUP" not in output:
                if shell.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(f"Shell failed to reach setup: {output[-2000:]!r}")
                if select.select([master], [], [], 0.1)[0]:
                    output = (output + os.read(master, 16384))[-32768:]
            nonce = healthy_nonce()
        finally:
            shell.send_signal(signal.SIGHUP)
            try:
                code = shell.wait(timeout=10)
            except subprocess.TimeoutExpired:
                shell.kill()
                shell.wait()
                raise
        assert code == 129, f"Expected Smith to handle SIGHUP, got {code}"
        return nonce
    finally:
        os.close(slave)
        os.close(master)


def exercise(home):
    # Use an allowlist so provider credentials, remote URLs, CLI overrides
    # and the developer's Smith profile cannot affect the test.
    env = {
        "HOME": str(home), "PATH": os.environ["PATH"], "TERM": "xterm-256color",
        "UV_OFFLINE": "1", "UV_NO_SYNC": "1", "UV_PYTHON_DOWNLOADS": "never",
    }

    def daemon(action):
        result = subprocess.run(
            [*CLI, "daemon", action], env=env, cwd=home, timeout=75,
            stdout=subprocess.PIPE, text=True, check=True,
        )
        return result.stdout

    require_free_port()
    close_terminal(env)
    require_free_port()
    print("PASS ordinary terminal shutdown released the listener")

    try:
        original = close_terminal(env, "daemon")
        assert healthy_nonce() == original
        assert "running" in daemon("status")
        assert "already running" in daemon("start")
        assert close_terminal(env) == original
        assert healthy_nonce() == original
        logs = daemon("logs")
        assert "Uvicorn" in logs or "server process" in logs, logs[-1000:]
        print("PASS daemon survived hangup, was reused by both modes and has logs")

        daemon("restart")
        replacement = healthy_nonce()
        assert replacement != original
        print("PASS restart replaced the worker")

        daemon("stop")
        require_free_port()
        daemon("start")
        assert healthy_nonce() != replacement
        print("PASS start launched a standalone worker without Ink")
    finally:
        daemon("stop")
    assert "stopped" in daemon("status")
    require_free_port()
    print("PASS stop released the listener")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so acceptance assertions are enabled.")
    if not (ROOT / "server/.venv/bin/python").exists() or not (ROOT / "shell/dist/daemon.js").exists():
        raise SystemExit(__doc__)
    with tempfile.TemporaryDirectory(prefix="smith-cli-") as directory:
        exercise(Path(directory).resolve())
