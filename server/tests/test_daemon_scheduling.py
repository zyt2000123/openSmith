"""Run scheduled jobs in a real daemon after the launching process exits."""
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx

from app import daemon
from common.paths import AppPaths


# Inject the offline model in the worker interpreter only. Keep the real
# launch handshake, background scheduling, engine, database, and HTTP routes.
_WORKER = """
import sys
from app import daemon
from app.services import engine_runtime, scheduler
from engine.llm.contracts import ChatResponse
from engine.llm.replay import ReplayLLM

scheduler.TICK_INTERVAL = 0.1
engine_runtime.build_llm_client = lambda config: ReplayLLM([ChatResponse(text="scheduled reply")])
daemon.main(sys.argv[1:])
"""

_LAUNCHER = """
import subprocess
import sys
from app.daemon import Daemon

spawn = subprocess.Popen

def offline_worker(command, **kwargs):
    index = command.index("-m")
    assert command[index + 1] == "app.daemon"
    command[index:index + 2] = ["-c", sys.argv[3]]
    return spawn(command, **kwargs)

subprocess.Popen = offline_worker
print(Daemon(int(sys.argv[1])).run(sys.argv[2]))
"""


def test_daemon_runs_due_work_after_launcher_exit_and_does_not_repeat_on_restart(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    paths = AppPaths.defaults()
    project = home / "project"
    project.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    service = daemon.Daemon(port)

    def launch(action: str) -> str:
        result = subprocess.run(
            [sys.executable, "-Es", "-c", _LAUNCHER, str(port), action, _WORKER],
            cwd=Path(daemon.__file__).resolve().parents[1],
            env={"HOME": str(home), "PATH": os.environ["PATH"]},
            timeout=60,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (result.stderr, service.run("logs"))
        assert "running" in service.run("status")
        return service.run("_identity")

    def schedule(client: httpx.Client, title: str) -> tuple[str, dict]:
        response = client.post("/auto-tasks", json={
            "title": title,
            "instruction": "Say hello",
            "working_dir": str(project),
            "trigger_type": "interval",
            "trigger_config": "3600",
        })
        task_id = response.raise_for_status().json()["id"]
        # Make only this task due. No manual trigger or system clock change.
        with closing(sqlite3.connect(paths.sqlite_path)) as db, db:
            db.execute(
                "UPDATE auto_tasks SET next_run_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", task_id),
            )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            tasks = client.get("/auto-tasks").raise_for_status().json()
            task = next(item for item in tasks if item["id"] == task_id)
            if task["run_count"]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(service.run("logs"))
        url = f"/auto-tasks/{task_id}/runs"
        run, = client.get(url).raise_for_status().json()
        assert run["status"] == "completed", run
        assert run["output"] == "scheduled reply"
        assert task["status"] == "idle" and task["run_count"] == 1
        assert task["next_run_at"] > task["last_run_at"]
        return url, run

    try:
        initial = launch("start")
        token = (paths.data_dir / "auth_token").read_text().strip()
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}/api/agent",
            trust_env=False,
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            url, original = schedule(client, "first")
            session, = client.get("/sessions").raise_for_status().json()
            assert launch("restart") != initial
            # A second completed job proves the new worker polled the same DB.
            schedule(client, "second")
            assert client.get(url).raise_for_status().json() == [original]
            history = client.get(f"/sessions/{session['id']}/messages").raise_for_status().json()
            assert [(message["role"], message["content"]) for message in history] == [
                ("user", "Say hello"),
                ("assistant", "scheduled reply"),
            ]
    finally:
        service.run("stop")
    assert "stopped" in service.run("status")
    with socket.create_server(("127.0.0.1", port)):
        pass
