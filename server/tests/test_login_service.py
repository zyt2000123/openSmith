"""No command in this suite registers a job in the host's service manager."""
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from unittest.mock import Mock

import pytest

from app import daemon
from app.infrastructure import login_service


@pytest.fixture(params=["darwin", "linux"])
def login(tmp_path, monkeypatch, request):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("AGENTSMITH_LLM_API_KEY", "never-copy-this")
    monkeypatch.setattr(login_service, "PLATFORM", request.param)
    state = {"enabled": request.param == "darwin", "active": False}

    def manager(*args, **kwargs):
        verb = args[0]
        if verb == "show" and "--property=LoadState" in args:
            return subprocess.CompletedProcess(args, 0, "not-found\n", "")
        if verb == "show" and "--property=ActiveState" in args:
            return subprocess.CompletedProcess(args, 0, "active\n" if state["active"] else "inactive\n", "")
        if verb == "print-disabled":
            flag = "enabled" if state["enabled"] else "disabled"
            return subprocess.CompletedProcess(args, 0, f'\t"{login_service._LABEL}" => {flag}\n', "")
        if verb == "is-enabled":
            if state["enabled"]:
                return subprocess.CompletedProcess(args, 0, "enabled\n", "")
            return subprocess.CompletedProcess(args, 1, "disabled\n", "")
        if verb == "print" and not state["active"]:
            return subprocess.CompletedProcess(args, 113, "", "not loaded")
        if verb in ("enable", "disable"):
            state["enabled"] = verb == "enable"
        if verb in ("start", "bootstrap", "kickstart", "stop", "bootout"):
            state["active"] = verb not in ("stop", "bootout")
        return subprocess.CompletedProcess(args, 0, "", "")

    control = Mock(side_effect=manager)
    control.state = state
    monkeypatch.setattr(login_service, "_control", control)
    service = daemon.Daemon()
    check = home / 'Smith $HOME 10% "UI".js'
    check.touch()
    return service, (sys.executable, str(check)), control


def test_login_is_opt_in_scoped_and_reversible(login, monkeypatch):
    service, verifier, control = login
    assert "disabled" in service.run("status")
    assert "disabled" in service.run("disable")
    control.assert_not_called()
    monkeypatch.setattr(service, "_wait_for_login", lambda: "running")
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    assert "enabled" in service.run("enable", verifier=verifier)
    config = service.login.path
    assert config.is_relative_to(Path.home())
    assert config.stat().st_mode & 0o077 == 0
    assert "never-copy-this" not in config.read_text()
    if login_service.PLATFORM == "darwin":
        record = plistlib.loads(config.read_bytes())
        assert record["KeepAlive"] == {"SuccessfulExit": False}
        assert record["RunAtLoad"] and record["ThrottleInterval"] >= 10
        assert record["ProgramArguments"][-3:] == ["_managed", *verifier]
        assert any("bootstrap" in c.args for c in control.call_args_list)
    else:
        unit = config.read_text()
        assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
        assert 'Smith $$HOME 10%% \\"UI\\".js' in unit
        assert any("enable" in c.args for c in control.call_args_list)
    assert "enabled" in service.run("status")
    # Manual stop lasts until the next login. Explicit start stays supervised.
    assert "stopped" in service.run("stop")
    assert config.exists()
    monkeypatch.setattr(service, "_launch", Mock(side_effect=AssertionError("unexpected unmanaged worker")))
    assert "running" in service.run("start")
    assert "running" in service.run("restart")
    assert "disabled" in service.run("disable")
    assert not config.exists() and "disabled" in service.run("status")


def test_foreign_or_modified_job_is_untouched(login, monkeypatch):
    service, verifier, control = login
    config = service.login.path
    config.parent.mkdir(parents=True)
    config.write_text("existing")
    for action in ("enable", "disable"):
        with pytest.raises(RuntimeError, match="unmanaged"):
            service.run(action, verifier=verifier)
    assert config.read_text() == "existing"
    config.unlink()
    config.symlink_to(verifier[1])
    with pytest.raises(RuntimeError):
        service.run("enable", verifier=verifier)
    control.assert_not_called()
    assert config.is_symlink()
    config.unlink()
    monkeypatch.setattr(service, "_wait_for_login", lambda: "running")
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    service.run("enable", verifier=verifier)
    config.write_text("customized")
    control.reset_mock()
    with pytest.raises(RuntimeError, match="unmanaged"):
        service.run("disable")
    assert config.read_text() == "customized"
    control.assert_not_called()


def test_registration_never_takes_over_a_manual_worker(login, monkeypatch):
    service, verifier, control = login
    monkeypatch.setattr(service, "_owner", lambda: (1, "a" * 32))
    monkeypatch.setattr(service, "_stop", Mock(side_effect=AssertionError("affected a live client")))
    with pytest.raises(RuntimeError, match="stop"):
        service.run("enable", verifier=verifier)
    service.run("disable")
    assert not service.login.path.exists()
    control.assert_not_called()


def test_first_enable_rolls_back_on_failed_readiness(login, monkeypatch):
    service, verifier, control = login
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("startup timeout")))
    with pytest.raises(RuntimeError, match="startup timeout"):
        service.run("enable", verifier=verifier)
    assert not service.login.path.exists()
    assert "disabled" in service.run("status")
    assert any("bootout" in c.args or "disable" in c.args for c in control.call_args_list)


def test_first_failed_enable_restores_preexisting_disabled_policy(login, monkeypatch):
    service, verifier, control = login
    control.state["enabled"] = False
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("not ready")))
    with pytest.raises(RuntimeError, match="not ready"):
        service.run("enable", verifier=verifier)
    assert not service.login.installed()
    assert not control.state["active"] and not control.state["enabled"]
    assert sum(c.args[0] == "disable" for c in control.call_args_list) == 1


def test_local_stop_survives_a_broken_login_record(login, monkeypatch):
    service, _, control = login
    service.login.receipt.write_text("broken")
    stop = Mock()
    monkeypatch.setattr(service, "_stop", stop)
    assert "untouched" in service.run("stop")
    stop.assert_called_once()
    control.assert_not_called()
    assert service.login.receipt.read_text() == "broken"


def test_failed_manager_and_rollback_preserve_initial_error(login, monkeypatch):
    service, verifier, control = login
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    initial = control.side_effect

    def failing(*args, **kwargs):
        if args[0] in ("show", "print", "print-disabled", "is-enabled"):
            return initial(*args, **kwargs)
        if args[0] in ("bootstrap", "daemon-reload"):
            control.state["active"] = True
            raise RuntimeError("first activation failure")
        raise RuntimeError("unload failure")

    control.side_effect = failing
    with pytest.raises(RuntimeError, match="first activation failure.*unload failure"):
        service.run("enable", verifier=verifier)
    assert not service.login.path.exists() and not service.login.receipt.exists()
    assert "disabled" in service.run("status")


@pytest.fixture
def paused(login, monkeypatch):
    service, verifier, control = login
    monkeypatch.setattr(service, "_listen", lambda: Mock())
    monkeypatch.setattr(service, "_wait_for_login", lambda: "running")
    service.run("enable", verifier=verifier)
    service.run("stop")
    control.reset_mock()
    return login


def test_registered_start_checks_port_before_waking_manager(paused, monkeypatch):
    service, _, control = paused
    monkeypatch.setattr(service, "_listen", Mock(side_effect=RuntimeError("port in use")))
    with pytest.raises(RuntimeError, match="port in use"):
        service.run("start")
    assert not control.state["active"] and control.state["enabled"]
    assert not any(c.args[0] in ("start", "bootstrap", "kickstart", "enable") for c in control.call_args_list)


@pytest.mark.parametrize("action", ["start", "restart", "enable"])
def test_existing_registration_survives_start_rollback_and_can_retry(paused, monkeypatch, action):
    service, verifier, control = paused
    with monkeypatch.context() as m:
        m.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("readiness timeout")))
        with pytest.raises(RuntimeError, match="readiness timeout"):
            service.run(action, verifier=verifier)
    assert service.login.installed() and control.state["enabled"]
    assert not control.state["active"], "pending manager retries survived failed activation"
    assert "running" in service.run("start")
    assert control.state["active"]


def test_failed_attachment_does_not_stop_existing_activation(paused, monkeypatch):
    service, _, control = paused
    control.state["active"] = True
    monkeypatch.setattr(service, "_status", lambda: ("starting", ""))
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("not ready")))
    with pytest.raises(RuntimeError, match="not ready.*smith daemon stop"):
        service.run("start")
    assert not any(c.args[0] in ("stop", "bootout") for c in control.call_args_list)
    assert control.state["active"]


def test_start_rollback_reports_unconfirmed_stop_and_outstanding_retries(paused, monkeypatch):
    service, _, control = paused
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("timeout")))
    monkeypatch.setattr(service.login, "pause", Mock(side_effect=RuntimeError("manager refused")))
    with pytest.raises(RuntimeError, match="timeout.*manager refused.*smith daemon stop"):
        service.run("start")
    assert service.login.installed()
    status = service.run("status")
    assert "stopped" in status and "retry" in status and "smith daemon stop" in status


def test_enable_repairs_disabled_login_without_restarting_healthy_worker(paused, monkeypatch):
    service, verifier, control = paused
    control.state.update(enabled=False, active=True)
    monkeypatch.setattr(service, "_status", lambda: ("running", ""))
    status = service.run("status")
    assert "registered" in status and "disabled" in status and "running" in status
    assert "enabled" in service.run("enable", verifier=verifier)
    assert "enabled" in service.run("status")
    assert "enabled" in service.run("enable", verifier=verifier)
    calls = [call.args[0] for call in control.call_args_list]
    assert calls.count("enable") == 1
    assert not set(calls).intersection({"stop", "start", "bootout", "bootstrap", "kickstart"})


def test_failed_repair_restores_previous_disabled_setting(paused, monkeypatch):
    service, verifier, control = paused
    control.state["enabled"] = False
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("failed activation")))
    with pytest.raises(RuntimeError, match="failed activation"):
        service.run("enable", verifier=verifier)
    assert service.login.installed()
    assert not control.state["enabled"] and not control.state["active"]


@pytest.mark.parametrize("login", ["linux"], indirect=True)
def test_linux_start_and_restart_never_change_disabled_login(paused):
    service, _, control = paused
    control.state["enabled"] = False
    for action in ("start", "restart"):
        assert "running" in service.run(action)
        assert "disabled" in service.run("status")
    calls = [call.args[0] for call in control.call_args_list]
    assert calls.count("start") == 2
    assert "enable" not in calls


@pytest.mark.parametrize("login", ["linux"], indirect=True)
def test_changed_xdg_path_preserves_owned_files_and_explains_retry(paused, monkeypatch):
    service, _, control = paused
    monkeypatch.setenv("XDG_CONFIG_HOME", str(Path.home() / "changed"))
    changed = daemon.Daemon()
    with pytest.raises(RuntimeError, match="XDG_CONFIG_HOME.*smith daemon disable"):
        changed.run("disable")
    assert "XDG_CONFIG_HOME" in changed.run("status")
    assert service.login.installed()
    control.assert_not_called()
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert "disabled" in daemon.Daemon().run("disable")


@pytest.mark.parametrize("action", ["stop", "disable"])
def test_stop_timeout_preserves_registration_with_retry_instructions(paused, monkeypatch, action):
    service, _, control = paused
    with monkeypatch.context() as m:
        m.setattr(service, "_stop", Mock(side_effect=RuntimeError("stop timeout")))
        with pytest.raises(RuntimeError, match=f"stop timeout.*registration.*smith daemon {action}"):
            service.run(action)
    assert service.login.installed()
    control.assert_not_called()
    assert "disabled" in service.run("disable")


def test_failed_request_can_be_partially_applied_by_manager(paused):
    service, _, control = paused
    manager = control.side_effect

    def timeout(*args, **kwargs):
        reply = manager(*args, **kwargs)
        if args[0] in ("start", "bootstrap"):
            assert control.state["active"]
            raise RuntimeError("request timed out")
        return reply

    control.side_effect = timeout
    with pytest.raises(RuntimeError, match="request timed out"):
        service.run("start")
    assert not control.state["active"] and control.state["enabled"]
    assert service.login.installed()


def test_observing_pending_retry_without_live_owner_never_cancels_it(paused, monkeypatch):
    service, _, control = paused
    control.state["active"] = True
    monkeypatch.setattr(service, "_wait_for_login", Mock(side_effect=RuntimeError("not ready")))
    with pytest.raises(RuntimeError, match="not ready.*smith daemon stop"):
        service.run("start")
    assert control.state["active"]
    assert all(c.kwargs.get("probe") for c in control.call_args_list)


@pytest.mark.parametrize("action", ["stop", "disable"])
def test_failure_to_unload_preserves_registration_for_retry(paused, action):
    service, _, control = paused
    control.state["active"] = True
    manager = control.side_effect

    def refuse(*args, **kwargs):
        if args[0] in ("stop", "bootout"):
            raise RuntimeError("unload failed")
        return manager(*args, **kwargs)

    control.side_effect = refuse
    with pytest.raises(RuntimeError, match=f"unload failed.*registration.*smith daemon {action}"):
        service.run(action)
    assert service.login.installed() and control.state["active"]
    control.side_effect = manager
    service.run(action)
    assert not control.state["active"]
    assert service.login.installed() == (action == "stop")


@pytest.mark.parametrize("login", ["linux"], indirect=True)
@pytest.mark.parametrize("command", ["disable", "daemon-reload"])
def test_partial_linux_removal_remains_retryable(paused, command):
    service, _, control = paused
    manager = control.side_effect

    def refuse(*args, **kwargs):
        if args[0] == command:
            raise RuntimeError("removal failed")
        return manager(*args, **kwargs)

    control.side_effect = refuse
    with pytest.raises(RuntimeError, match="removal failed.*smith daemon disable"):
        service.run("disable")
    assert service.login.installed()
    assert control.state["enabled"] == (command == "disable")
    control.side_effect = manager
    assert "disabled" in service.run("disable")
    assert not service.login.installed()


def test_manager_unavailable_does_not_claim_login_enabled(paused):
    service, verifier, control = paused
    control.side_effect = RuntimeError("manager unavailable")
    status = service.run("status")
    assert "registered" in status and "unknown" in status and "enabled" not in status
    with pytest.raises(RuntimeError, match="manager unavailable"):
        service.run("enable", verifier=verifier)
    assert all(c.kwargs.get("probe") for c in control.call_args_list)


def test_enable_checks_policy_after_manager_reports_success(paused, monkeypatch):
    service, verifier, control = paused
    control.state.update(active=True, enabled=False)
    manager = control.side_effect

    def ignore(*args, **kwargs):
        if args[0] == "enable":
            return subprocess.CompletedProcess(args, 0, "", "")
        return manager(*args, **kwargs)

    control.side_effect = ignore
    monkeypatch.setattr(service, "_status", lambda: ("running", ""))
    with pytest.raises(RuntimeError, match="still disabled"):
        service.run("enable", verifier=verifier)
    assert control.state["active"] and not control.state["enabled"]


@pytest.mark.parametrize("login", ["linux"], indirect=True)
def test_disable_does_not_remove_files_if_policy_is_still_enabled(paused):
    service, _, control = paused
    manager = control.side_effect

    def ignore(*args, **kwargs):
        if args[0] == "disable":
            return subprocess.CompletedProcess(args, 0, "", "")
        return manager(*args, **kwargs)

    control.side_effect = ignore
    with pytest.raises(RuntimeError, match="still enabled.*smith daemon disable"):
        service.run("disable")
    assert service.login.installed() and control.state["enabled"]


@pytest.mark.parametrize("login", ["darwin"], indirect=True)
@pytest.mark.parametrize(("entry", "policy"), [
    ('"other" => disabled', "enabled"),
    ('"io.opensmith.daemon" => disabled', "disabled"),
    ('"io.opensmith.daemon" => true', "disabled"),
    ('"io.opensmith.daemon" => false', "enabled"),
    ('"io.opensmith.daemon" => ???', "unknown"),
])
def test_launchd_disabled_overrides_are_distinct_from_loaded_state(paused, entry, policy):
    service, _, control = paused
    manager = control.side_effect

    def overrides(*args, **kwargs):
        if args[0] == "print-disabled":
            return subprocess.CompletedProcess(args, 0, f"disabled services = {{\n\t{entry}\n}}\n", "")
        return manager(*args, **kwargs)

    control.side_effect = overrides
    status = service.run("status")
    assert f"Login: {policy}" in status and "unloaded" in status


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["wrong", "error", "verified", "late"])
async def test_login_verifier_gates_profile_writes(tmp_path, outcome):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import time

    nonce = "b" * 32
    script = tmp_path / "verifier.py"
    script.write_text(
        "import sys, time\n"
        + ("time.sleep(5)\n" if outcome == "late" else "")
        + ("print('wrong')\n" if outcome == "wrong" else "print('SMITH_VERIFIED', sys.argv[1])\n")
        + ("sys.exit(1)\n" if outcome == "error" else "")
    )
    gate = SimpleNamespace(ready=asyncio.Event(), prepare=AsyncMock())
    server = SimpleNamespace(started=True, should_exit=False)
    deadline = time.monotonic() + (0.1 if outcome == "late" else 5)
    await daemon._verify_login((sys.executable, str(script)), nonce, gate, server, deadline)
    assert gate.ready.is_set() == (outcome == "verified")
    assert server.should_exit == (outcome != "verified")
    assert gate.prepare.await_count == (1 if outcome == "verified" else 0)


def test_controls_are_scoped_to_current_user(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(login_service.subprocess, "run", run)
    for platform, command in [("linux", ["/usr/bin/systemctl", "--user"]), ("darwin", ["/bin/launchctl"])]:
        monkeypatch.setattr(login_service, "PLATFORM", platform)
        login_service._control("test-command")
        assert run.call_args.args[0] == [*command, "test-command"]
        assert run.call_args.kwargs["timeout"] == 10
