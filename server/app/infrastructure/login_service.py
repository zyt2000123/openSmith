"""Opt-in per-user login service. Also usable by the isolated stop controller."""
from __future__ import annotations

from functools import partial
import hashlib
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys

from common.paths import _ensure_real_path

PLATFORM = sys.platform
_LABEL = "io.opensmith.daemon"
_UNIT = f"{_LABEL}.service"
_CONTROLLER = Path(__file__).resolve().parents[1] / "daemon.py"
_PYTHON = _CONTROLLER.parents[1] / ".venv/bin/python"


def _control(*args: str, probe: bool = False) -> subprocess.CompletedProcess:
    """Never run a shell, elevate, or pass a project-controlled executable."""
    program = ["/bin/launchctl"] if PLATFORM == "darwin" else ["/usr/bin/systemctl", "--user"]
    try:
        result = subprocess.run(
            [*program, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=4 if probe else 10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"User service manager unavailable ({program[0]}): {exc}") from exc
    if not probe and result.returncode:
        raise RuntimeError(f"{program[0]} {args[0]} failed: {result.stderr.strip() or result.returncode}")
    return result


def _unit_argument(value: str) -> str:
    # systemd performs specifier and environment expansion even inside quotes.
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{value}"'


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class LoginService:
    def __init__(self, root: Path):
        self.receipt = root / "login.sha256"
        self.domain = f"gui/{os.getuid()}"
        if PLATFORM == "darwin":
            self.path = Path.home() / "Library/LaunchAgents" / f"{_LABEL}.plist"
        else:
            config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
            if not config.is_absolute():
                config = Path.home() / ".config"
            self.path = config / "systemd/user" / _UNIT

    def definition(self, node: str, check: str) -> bytes:
        if PLATFORM not in ("darwin", "linux"):
            raise RuntimeError("Login services require macOS or Linux with systemd --user.")
        argv = [str(_PYTHON), "-I", str(_CONTROLLER), "_managed", node, check]
        for path in (_PYTHON, _CONTROLLER, Path(node), Path(check)):
            if not path.is_absolute() or not path.is_file() or any(ord(c) < 32 for c in str(path)):
                raise RuntimeError(f"Missing or invalid service path: {path}. Run uv sync and rebuild the shell.")
        if not os.access(_PYTHON, os.X_OK) or not os.access(node, os.X_OK):
            raise RuntimeError("Smith needs executable Python and Node installations.")
        if PLATFORM == "darwin":
            return plistlib.dumps({
                "Label": _LABEL, "ProgramArguments": argv, "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 15,
                "ExitTimeOut": 30,
            })
        return (
            "[Unit]\nDescription=Smith background service\nStartLimitIntervalSec=120\nStartLimitBurst=5\n"
            "\n[Service]\nType=exec\nExecStart=" + " ".join(map(_unit_argument, argv)) +
            "\nRestart=on-failure\nRestartSec=15\nTimeoutStopSec=30\n"
            "\n[Install]\nWantedBy=default.target\n"
        ).encode()

    def _digest(self, data: bytes) -> bytes:
        return hashlib.sha256(os.fsencode(self.path) + b"\0" + data).hexdigest().encode()

    def installed(self) -> bool:
        """Only operate on the exact definition created by this Smith profile."""
        if not os.path.lexists(self.receipt) and not os.path.lexists(self.path):
            return False
        hint = (
            " Restore the original XDG_CONFIG_HOME (unset it if previously unset)."
            if PLATFORM == "linux" and os.path.lexists(self.receipt) else ""
        )
        error = RuntimeError(f"Refusing unmanaged or changed login service: {self.path}.{hint}")
        for path in (self.path, self.receipt):
            _ensure_real_path(path, label="login service")
            try:
                info = path.lstat()
            except FileNotFoundError:
                raise error from None
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > 65536):
                raise error
        if self._digest(self.path.read_bytes()) != self.receipt.read_bytes():
            raise error
        return True

    def register(self, verifier: tuple[str, str]) -> None:
        data = self.definition(*verifier)
        _ensure_real_path(self.path, label="login service")
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if PLATFORM == "darwin":
            if self._loaded():
                raise RuntimeError(f"A service named {_LABEL} already exists in this login session.")
        else:
            state = _control("show", "--property=LoadState", "--value", _UNIT, probe=True)
            if state.stdout.strip() != "not-found":
                raise RuntimeError(f"Cannot register {_UNIT}: {state.stderr.strip() or 'unit already exists'}")
        self._write_files(data)

    def _write_files(self, data: bytes) -> None:
        _write_new(self.path, data)
        try:
            _write_new(self.receipt, self._digest(data))
        except BaseException:
            self.path.unlink()
            raise

    def _loaded(self) -> bool:
        result = _control("print", f"{self.domain}/{_LABEL}", probe=True)
        if result.returncode == 113:  # launchctl: service not found
            return False
        if result.returncode:
            raise RuntimeError(f"Cannot query the login service: {result.stderr.strip()}")
        return True

    def activation(self) -> str:
        """A manager may still be retrying even when the owner lock is free."""
        if PLATFORM == "darwin":
            return "loaded" if self._loaded() else "unloaded"
        result = _control("show", "--property=ActiveState", "--value", _UNIT, probe=True)
        state = result.stdout.strip()
        if result.returncode or state not in (
            "active", "activating", "deactivating", "reloading", "refreshing",
            "maintenance", "inactive", "failed",
        ):
            raise RuntimeError(f"Cannot query service activity: {result.stderr.strip() or state}")
        return state

    @staticmethod
    def may_retry(activation: str) -> bool:
        return activation not in ("inactive", "failed", "unloaded")

    def enablement(self) -> str:
        """Probe persistent login policy separately from files and activity."""
        if PLATFORM == "darwin":
            result = _control("print-disabled", self.domain, probe=True)
            if result.returncode:
                raise RuntimeError(f"Cannot query login policy: {result.stderr.strip()}")
            for line in result.stdout.splitlines():
                name, _, value = line.partition("=>")
                if name.strip().strip('"') != _LABEL:
                    if f'"{_LABEL}"' in line:
                        raise RuntimeError(f"Unknown launchd disabled override for {_LABEL}.")
                    continue
                flag = value.strip().rstrip(";,").lower()
                if flag in ("disabled", "true", "1"):
                    return "disabled"
                if flag in ("enabled", "false", "0"):
                    return "enabled"
                raise RuntimeError(f"Unknown launchd disabled override for {_LABEL}.")
            # A registered RunAtLoad agent is enabled unless overridden.
            if "{" not in result.stdout or "}" not in result.stdout:
                raise RuntimeError("Cannot read launchd disabled overrides.")
            return "enabled"
        result = _control("is-enabled", _UNIT, probe=True)
        value = result.stdout.strip()
        if (result.returncode == 0 and value in ("enabled", "enabled-runtime")
                or result.returncode == 1 and value == "disabled"):
            return value
        raise RuntimeError(f"Cannot verify login policy: {result.stderr.strip() or value}")

    def set_enabled(self, enabled: bool) -> None:
        target = f"{self.domain}/{_LABEL}" if PLATFORM == "darwin" else _UNIT
        _control("enable" if enabled else "disable", target)
        if (self.enablement() == "enabled") != enabled:
            state = "disabled" if enabled else "enabled"
            raise RuntimeError(f"Login service still {state}. Check the user service manager.")

    def reload(self) -> None:
        if PLATFORM == "linux":
            _control("daemon-reload")

    def start(self) -> None:
        if PLATFORM == "darwin":
            _control("bootstrap", self.domain, str(self.path))
        else:
            _control("start", _UNIT)

    def pause(self) -> None:
        # The foreground worker has already acknowledged stop via its FIFO.
        # Also cancel a pending crash retry. Leave login registration intact.
        if PLATFORM == "darwin":
            if self._loaded():
                _control("bootout", self.domain, str(self.path))
        else:
            _control("stop", _UNIT)

    def unregister(self) -> None:
        if not self.installed():
            return
        if PLATFORM == "linux":
            self.set_enabled(False)
        data = self._remove_files()
        try:
            self.reload()
        except (RuntimeError, OSError):
            # Keep ownership verifiable for a subsequent disable attempt.
            if data is not None:
                self._write_files(data)
            raise

    def _remove_files(self) -> bytes | None:
        if not self.installed():
            return None
        data = self.path.read_bytes()
        self.path.unlink()
        try:
            self.receipt.unlink()
        except OSError:
            _write_new(self.path, data)
            raise
        return data

    def rollback(self, cause: BaseException, *, fresh: bool, requested: bool, repaired: bool) -> None:
        """Only undo this command's changes, even when one cleanup step fails."""
        steps = []
        if requested or fresh:
            steps.append(self.pause)
        if repaired:
            steps.append(partial(self.set_enabled, False))
        if fresh:
            steps.extend((self._remove_files, self.reload))
        errors = []
        for undo in steps:
            try:
                undo()
            except (RuntimeError, OSError) as exc:
                errors.append(str(exc))
        if errors:
            hint = "Check smith daemon status and your user service manager."
            if requested and not fresh:
                hint += " The manager may retry. Run smith daemon stop to cancel retries."
            raise RuntimeError(f"{cause}. Login cleanup reported: {' / '.join(errors)}. {hint}") from cause
