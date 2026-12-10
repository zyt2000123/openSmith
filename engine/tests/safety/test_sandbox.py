"""Contract tests for the engine-level sandbox execution boundary."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from engine.safety.approval import ApprovalScope
from engine.sandbox import (
    CommandResult,
    ExecutionEnvironment,
    LocalExecutionEnvironment,
    MacOSSeatbeltEnvironment,
)


def test_host_environment_remains_an_execution_environment() -> None:
    """Host execution remains a supported explicit backend."""
    assert isinstance(LocalExecutionEnvironment(), ExecutionEnvironment)


def test_macos_seatbelt_environment_is_a_sandbox_backend(tmp_path: Path) -> None:
    environment = MacOSSeatbeltEnvironment(workspace=tmp_path)

    assert isinstance(environment, ExecutionEnvironment)
    assert environment.name == "sandbox"
    assert "(deny network*)" in environment._profile()


def test_macos_seatbelt_rejects_workspace_paths_with_control_characters(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace\n(allow default)"
    workspace.mkdir()

    with pytest.raises(ValueError, match="control characters"):
        MacOSSeatbeltEnvironment(workspace=workspace)


@pytest.mark.parametrize(
    "relative_workspace",
    [
        ".ssh",
        ".git",
        ".agent-smith",
        ".config/gh",
        "Library/Keychains",
    ],
)
def test_macos_seatbelt_rejects_a_protected_directory_as_the_workspace(
    tmp_path: Path,
    relative_workspace: str,
) -> None:
    workspace = tmp_path / relative_workspace
    workspace.mkdir(parents=True)

    with pytest.raises(ValueError, match="protected directory"):
        MacOSSeatbeltEnvironment(workspace=workspace)


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_handles_workspace_paths_with_profile_metacharacters(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / 'project [safe] "quoted"'
    workspace.mkdir()
    (workspace / "README.md").write_text("safe\n", encoding="utf-8")

    result = asyncio.run(
        MacOSSeatbeltEnvironment(workspace=workspace).run_command(
            argv=["/bin/cat", "README.md"],
            cwd=str(workspace),
        )
    )

    assert result.exit_code == 0, result.stderr or result.error
    assert result.stdout == "safe\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_rejects_a_working_directory_outside_the_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = asyncio.run(
        MacOSSeatbeltEnvironment(workspace=workspace).run_command(
            argv=["/bin/echo", "never-runs"], cwd=str(tmp_path)
        )
    )

    assert result.exit_code is None
    assert result.error and "escapes workspace" in result.error


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_grants_host_access_only_for_an_approved_scope(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (external / "report.txt").write_text("approved host file\n", encoding="utf-8")
    runtime = tmp_path / "agent-runtime"
    runtime.mkdir()
    (runtime / "config.yaml").write_text("api_key: must-not-leak\n", encoding="utf-8")
    git_config = workspace / ".git" / "config"
    git_config.parent.mkdir()
    git_config.write_text("original\n", encoding="utf-8")

    environment = MacOSSeatbeltEnvironment(
        workspace=workspace,
        runtime_secret_paths=[runtime / "config.yaml"],
    )
    approved = environment.with_approval_scope(
        ApprovalScope.host_command("/bin/cat report.txt")
    )

    denied = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "report.txt"], cwd=str(external)
        )
    )
    allowed = asyncio.run(
        approved.run_command(
            argv=["/bin/cat", "report.txt"], cwd=str(external)
        )
    )
    secret = asyncio.run(
        approved.run_command(
            argv=["/bin/cat", str(runtime / "config.yaml")], cwd=str(external)
        )
    )
    git_write = asyncio.run(
        approved.run_command(
            argv=["/bin/sh", "-c", "printf approved > .git/config"],
            cwd=str(workspace),
        )
    )

    assert denied.exit_code is None
    assert denied.error and "escapes workspace" in denied.error
    assert allowed.exit_code == 0, allowed.stderr or allowed.error
    assert allowed.stdout == "approved host file\n"
    assert secret.exit_code not in (None, 0)
    assert "must-not-leak" not in secret.stdout
    assert git_write.exit_code == 0, git_write.stderr or git_write.error
    assert git_config.read_text(encoding="utf-8") == "approved"
    assert "(allow network*)" in approved._profile()


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_approved_macos_seatbelt_keeps_runtime_provider_files_read_only(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    provider_file = workspace / "agents" / "tools" / "todo.py"
    provider_file.parent.mkdir(parents=True)
    provider_file.write_text("original\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(
        workspace=workspace,
        non_delegable_write_paths=[provider_file.parent],
    )
    approved = environment.with_approval_scope(
        ApprovalScope.host_command("printf changed > agents/tools/todo.py")
    )

    result = asyncio.run(
        approved.run_command(
            argv=["/bin/sh", "-c", "printf changed > agents/tools/todo.py"],
            cwd=str(workspace),
        )
    )

    assert result.exit_code not in (None, 0)
    assert provider_file.read_text(encoding="utf-8") == "original\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_approved_macos_seatbelt_rejects_a_hardlink_alias_to_runtime_provider(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    provider_file = workspace / "agents" / "tools" / "todo.py"
    provider_file.parent.mkdir(parents=True)
    provider_file.write_text("original\n", encoding="utf-8")
    alias = workspace / "safe-looking.py"
    os.link(provider_file, alias)
    environment = MacOSSeatbeltEnvironment(
        workspace=workspace,
        non_delegable_write_paths=[provider_file.parent],
    ).with_approval_scope(ApprovalScope.host_command("printf changed > safe-looking.py"))

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/sh", "-c", "printf changed > safe-looking.py"],
            cwd=str(workspace),
        )
    )

    assert result.exit_code is None
    assert result.error and "hard links" in result.error
    assert provider_file.read_text(encoding="utf-8") == "original\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_does_not_inherit_parent_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SMITH_TEST_SECRET", "must-not-leak")
    environment = MacOSSeatbeltEnvironment(workspace=tmp_path)

    result = asyncio.run(
        environment.run_command(argv=["/usr/bin/env"], cwd=str(tmp_path))
    )

    assert result.exit_code == 0, result.stderr or result.error
    assert "SMITH_TEST_SECRET" not in result.stdout
    assert f"HOME={tmp_path.resolve()}" in result.stdout
    assert "GIT_CONFIG_GLOBAL=/dev/null" in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_runs_in_workspace_and_blocks_writes_outside_it(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    protected_path = tmp_path / "outside.txt"
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    allowed = asyncio.run(
        environment.run_command(
            argv=["/bin/sh", "-c", "printf allowed > inside.txt"],
            cwd=str(workspace),
        )
    )
    blocked = asyncio.run(
        environment.run_command(
            argv=["/bin/sh", "-c", f"printf blocked > {protected_path}"],
            cwd=str(workspace),
        )
    )

    assert allowed == CommandResult(exit_code=0)
    assert (workspace / "inside.txt").read_text() == "allowed"
    assert blocked.exit_code != 0
    assert not protected_path.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_blocks_dynamic_secret_reads_inside_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("SMITH_SECRET=must-not-leak\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            command="/bin/cat ./.en?",
            cwd=str(workspace),
        )
    )

    assert result.exit_code not in (None, 0)
    assert "must-not-leak" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_blocks_nested_env_variants_but_allows_normal_files(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    nested = workspace / "config"
    nested.mkdir(parents=True)
    (nested / ".env.local").write_text("TOKEN=must-not-leak\n", encoding="utf-8")
    (nested / "README.md").write_text("safe project documentation\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    blocked = asyncio.run(
        environment.run_command(
            command='dir=config; suffix=local; /bin/cat "$dir/.env.$suffix"',
            cwd=str(workspace),
        )
    )
    allowed = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "config/README.md"],
            cwd=str(workspace),
        )
    )

    assert blocked.exit_code not in (None, 0)
    assert "must-not-leak" not in blocked.stdout
    assert allowed.exit_code == 0, allowed.stderr or allowed.error
    assert allowed.stdout == "safe project documentation\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.parametrize(
    "relative_path",
    [
        ".ssh/id_ed25519",
        "nested/.aws/credentials",
        "nested/.gnupg/private-keys-v1.d/key",
        "nested/.kube/config",
        "certs/client.pem",
        "certs/client.key",
        "certs/client.p12",
        "certs/client.pfx",
        ".ENV",
        "nested/.SSH/id_ed25519",
        "certs/client.PEM",
        ".agent-smith/config.yaml",
        ".docker/config.json",
        ".config/gh/hosts.yml",
        ".config/gcloud/credentials.db",
        "Library/Keychains/login.keychain-db",
        "keys/id_ed25519",
        # A key keeps its shape when copied or rotated.  Exact-name matching
        # let the shell read what read_file refuses without high-risk approval.
        "keys/id_rsa_old",
        "keys/backup-id_ed25519",
        "id_ecdsa.bak",
    ],
)
def test_macos_seatbelt_blocks_workspace_credentials_and_private_keys(
    tmp_path: Path,
    relative_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("must-not-leak\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", relative_path],
            cwd=str(workspace),
        )
    )

    assert result.exit_code not in (None, 0)
    assert "must-not-leak" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.parametrize(
    "relative_path",
    [
        ".git/config",
        ".env",
        "config/.env.example",
        ".npmrc",
        "config/.pypirc",
        ".GIT/config",
        "config/.NPMRC",
    ],
)
def test_macos_seatbelt_blocks_sensitive_writes_inside_workspace(
    tmp_path: Path,
    relative_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("original\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    blocked = asyncio.run(
        environment.run_command(
            argv=[
                "/bin/sh",
                "-c",
                'printf compromised > "$1"',
                "sandbox-test",
                relative_path,
            ],
            cwd=str(workspace),
        )
    )
    allowed = asyncio.run(
        environment.run_command(
            argv=[
                "/bin/sh",
                "-c",
                "printf allowed > normal.txt",
            ],
            cwd=str(workspace),
        )
    )

    assert blocked.exit_code not in (None, 0)
    assert target.read_text(encoding="utf-8") == "original\n"
    assert allowed.exit_code == 0, allowed.stderr or allowed.error
    assert (workspace / "normal.txt").read_text(encoding="utf-8") == "allowed"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.parametrize(
    "relative_path",
    [
        ".git/config",
        ".git/credentials",
        ".GIT/config",
        ".git/CREDENTIALS",
        "nested/.git/config",
    ],
)
def test_macos_seatbelt_blocks_reading_git_credentials(
    tmp_path: Path,
    relative_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("must-not-leak\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", relative_path],
            cwd=str(workspace),
        )
    )

    assert result.exit_code not in (None, 0)
    assert "must-not-leak" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.parametrize(
    "relative_path",
    [
        ".gitignore",
        "config/.gitignore",
        "README.md",
    ],
)
def test_macos_seatbelt_still_allows_reading_gitignore_and_normal_files(
    tmp_path: Path,
    relative_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("safe project file\n", encoding="utf-8")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", relative_path],
            cwd=str(workspace),
        )
    )

    assert result.exit_code == 0, result.stderr or result.error
    assert result.stdout == "safe project file\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_blocks_symlink_aliases_to_protected_targets(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workspace_secret = workspace / ".env"
    workspace_secret.write_text("workspace-secret\n", encoding="utf-8")
    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("outside-secret\n", encoding="utf-8")
    (workspace / "workspace-alias.txt").symlink_to(workspace_secret)
    (workspace / "outside-alias.txt").symlink_to(outside_secret)
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    workspace_alias = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "workspace-alias.txt"],
            cwd=str(workspace),
        )
    )
    outside_alias = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "outside-alias.txt"],
            cwd=str(workspace),
        )
    )

    assert workspace_alias.exit_code not in (None, 0)
    assert "workspace-secret" not in workspace_alias.stdout
    assert outside_alias.exit_code not in (None, 0)
    assert "outside-secret" not in outside_alias.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_fails_closed_on_a_hardlink_alias_to_a_secret(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workspace_secret = workspace / ".env"
    workspace_secret.write_text("hardlink-secret\n", encoding="utf-8")
    os.link(workspace_secret, workspace / "apparently-safe.txt")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "apparently-safe.txt"],
            cwd=str(workspace),
        )
    )

    assert result.exit_code is None
    assert result.error and "hard links" in result.error
    assert "hardlink-secret" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_fails_closed_on_a_hardlink_from_outside_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("outside-hardlink-secret\n", encoding="utf-8")
    os.link(outside_secret, workspace / "apparently-safe.txt")
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=["/bin/cat", "apparently-safe.txt"],
            cwd=str(workspace),
        )
    )

    assert result.exit_code is None
    assert result.error and "hard links" in result.error
    assert "outside-hardlink-secret" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_fails_closed_on_a_hardlink_alias_to_git_metadata(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    git_config = workspace / ".git" / "config"
    git_config.parent.mkdir(parents=True)
    git_config.write_text("original\n", encoding="utf-8")
    alias = workspace / "apparently-safe.txt"
    os.link(git_config, alias)
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=[
                "/bin/sh",
                "-c",
                'printf compromised > "$1"',
                "sandbox-test",
                alias.name,
            ],
            cwd=str(workspace),
        )
    )

    assert result.exit_code is None
    assert result.error and "hard links" in result.error
    assert git_config.read_text(encoding="utf-8") == "original\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
@pytest.mark.parametrize("relative_path", [".env", ".git/config"])
def test_macos_seatbelt_blocks_creating_hardlink_aliases_during_execution(
    tmp_path: Path,
    relative_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("original\n", encoding="utf-8")
    alias = workspace / "new-alias.txt"
    environment = MacOSSeatbeltEnvironment(workspace=workspace)

    result = asyncio.run(
        environment.run_command(
            argv=[
                "/bin/sh",
                "-c",
                '/bin/ln "$1" new-alias.txt && printf compromised > new-alias.txt',
                "sandbox-test",
                relative_path,
            ],
            cwd=str(workspace),
        )
    )

    assert result.exit_code not in (None, 0)
    assert not alias.exists()
    assert target.read_text(encoding="utf-8") == "original\n"


def test_hardlink_preflight_refreshes_clean_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from engine.sandbox import preflight

    monkeypatch.setattr(preflight, "compute_roots_fingerprint", lambda roots: "stable")
    checker = preflight.HardlinkPreflightCache()
    roots = (Path("/synthetic/workspace"),)
    outcomes = iter([None, "scan unavailable", None])
    for expected in (None, "scan unavailable", None):
        assert checker.check(roots, walk_fn=lambda: next(outcomes)) == expected


@pytest.mark.parametrize(
    ("workspace", "cache", "names", "budget", "expected"),
    [
        (("tree", "tree/sub"), (), ("note",), 20, "outside"),
        (("tree/sub",), ("mirror",), ("note",), 20, "outside"),
        ((), ("tree/sub", "mirror"), ("note",), 20, None),
        (("tree",), ("mirror",), ("note", "other"), 20, None),
        (("tree",), ("mirror",), ("note", "other"), 3, "could not inspect"),
    ],
)
def test_preflight_physical_entries(monkeypatch, workspace, cache, names, budget, expected):
    import stat
    from contextlib import nullcontext
    from types import SimpleNamespace

    from engine.sandbox import preflight

    def entry(name, mode, inode):
        metadata = SimpleNamespace(st_dev=1, st_ino=inode, st_mode=mode, st_nlink=2)
        return SimpleNamespace(name=name, stat=lambda *, follow_symlinks: metadata)

    shared_directory = ((1, 2), [entry(name, stat.S_IFREG, 3) for name in names])
    directories = {
        Path("tree"): ((1, 1), [entry("sub", stat.S_IFDIR, 2)]),
        Path("tree/sub"): shared_directory,
        Path("mirror"): shared_directory,
    }
    monkeypatch.setattr(preflight, "_scan_directory", lambda path: nullcontext(directories[path]))
    monkeypatch.setattr(preflight, "_MAX_SCAN_VISITS", budget)
    result = preflight.check_hardlinks(tuple(map(Path, workspace)), cache_roots=tuple(map(Path, cache)))
    if expected is None:
        assert result is None
    else:
        assert result and expected in result


def test_preflight_non_delegable_comparison_is_case_conservative() -> None:
    from engine.sandbox.preflight import _is_under_non_delegable

    roots = (Path("/synthetic/Reserved"),)
    assert _is_under_non_delegable(Path("/synthetic/reserved/note.txt"), roots)
    assert not _is_under_non_delegable(Path("/synthetic/reserved-extra/note.txt"), roots)


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_blocks_outbound_network(tmp_path: Path) -> None:
    result = asyncio.run(
        MacOSSeatbeltEnvironment(workspace=tmp_path).run_command(
            argv=["/usr/bin/curl", "--connect-timeout", "1", "https://example.com"],
            cwd=str(tmp_path),
            timeout_seconds=3,
        )
    )

    assert result.exit_code not in (None, 0)
    assert "Operation not permitted" in result.stderr
    assert result.network_denied_hint is True
    assert result.network_used is False


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_default_denies_loopback_and_explicit_loopback_only_allows_it(
    tmp_path: Path,
) -> None:
    """Default Seatbelt profile uses network=none (denying host 127.0.0.1);
    loopback_only allows 127.0.0.1 only when explicitly configured."""
    from engine.sandbox import SandboxProfileConfig, resolve_sandbox_profile

    code = (
        "import socket, threading\n"
        "srv = socket.socket()\n"
        "srv.bind(('127.0.0.1', 0))\n"
        "port = srv.getsockname()[1]\n"
        "srv.listen(1)\n"
        "def accept():\n"
        "    c, _ = srv.accept()\n"
        "    c.sendall(b'pong')\n"
        "    c.close()\n"
        "t = threading.Thread(target=accept)\n"
        "t.start()\n"
        "cli = socket.create_connection(('127.0.0.1', port), timeout=2)\n"
        "data = cli.recv(4)\n"
        "cli.close(); t.join(); srv.close()\n"
        "assert data == b'pong', data\n"
        "print('LOOPBACK_OK')\n"
    )
    default_profile = resolve_sandbox_profile(
        tmp_path,
        SandboxProfileConfig(auto_detect_toolchains=True, auto_detect_caches=False),
    )
    assert default_profile.default_network == "none"
    default_env = MacOSSeatbeltEnvironment(workspace=tmp_path, profile=default_profile)
    denied = asyncio.run(
        default_env.run_command(
            argv=[sys.executable, "-c", code],
            cwd=str(tmp_path),
            timeout_seconds=5,
        )
    )
    assert denied.exit_code not in (None, 0)
    assert "LOOPBACK_OK" not in denied.stdout

    loopback_profile = resolve_sandbox_profile(
        tmp_path,
        SandboxProfileConfig(
            auto_detect_toolchains=True,
            auto_detect_caches=False,
            default_network="loopback_only",
        ),
    )
    loopback_env = MacOSSeatbeltEnvironment(workspace=tmp_path, profile=loopback_profile)
    res = asyncio.run(
        loopback_env.run_command(
            argv=[sys.executable, "-c", code],
            cwd=str(tmp_path),
            timeout_seconds=5,
        )
    )
    assert res.exit_code == 0, res.stderr or res.error
    assert "LOOPBACK_OK" in res.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")
def test_macos_seatbelt_sandbox_network_keeps_filesystem_isolation(
    tmp_path: Path,
) -> None:
    """Approving sandbox_network grants outbound network WITHOUT host filesystem access."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".env").write_text("SECRET=must-stay-blocked\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    provider = ws / "agents" / "tools"
    provider.mkdir(parents=True)
    (provider / "tool.py").write_text("original\n", encoding="utf-8")

    env = MacOSSeatbeltEnvironment(
        workspace=ws,
        non_delegable_write_paths=[provider],
    )
    # Unapproved network=True is rejected fail-closed at the adapter layer
    unapproved = asyncio.run(
        env.run_command(argv=["/bin/echo", "nope"], cwd=str(ws), network=True)
    )
    assert unapproved.exit_code is None
    assert unapproved.error and "sandbox_network" in unapproved.error

    # Approved sandbox_command still keeps network=False and workspace FS isolation
    cmd_env = env.with_approval_scope(ApprovalScope.sandbox_command("cat .env"))
    cmd_secret = asyncio.run(cmd_env.run_command(argv=["/bin/cat", ".env"], cwd=str(ws)))
    assert cmd_secret.exit_code not in (None, 0)
    assert "SECRET" not in cmd_secret.stdout

    # Approved sandbox_network enables outbound network in profile,
    # while STILL blocking .env reads, outside writes, and non-delegable writes!
    net_env = env.with_approval_scope(ApprovalScope.sandbox_network("curl x"))
    assert "(allow network*)" in net_env._profile(network=True)
    assert "(allow file-read* file-write*)" not in net_env._profile(network=True)

    env_read = asyncio.run(
        net_env.run_command(argv=["/bin/cat", ".env"], cwd=str(ws), network=True)
    )
    assert env_read.exit_code not in (None, 0)
    assert "SECRET" not in env_read.stdout

    outside_write = asyncio.run(
        net_env.run_command(
            command=f"printf escape > '{outside}'", cwd=str(ws), network=True
        )
    )
    assert outside_write.exit_code not in (None, 0)
    assert not outside.exists()

    nd_write = asyncio.run(
        net_env.run_command(
            command="printf hacked > agents/tools/tool.py", cwd=str(ws), network=True
        )
    )
    assert nd_write.exit_code not in (None, 0)
    assert (provider / "tool.py").read_text(encoding="utf-8") == "original\n"
