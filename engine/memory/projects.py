"""Physical storage boundaries for Smith's two rendered memory views."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from common.paths import PRIVATE_DIR_MODE
from common.projects import project_root

_KEY = re.compile("[0-9a-f]{64}")
_EXPECTED_STORE: ContextVar[tuple[Path, tuple[int, int]] | None] = ContextVar(
    "expected_memory_store", default=None,
)


def _safe_project_path(profile: Path, key: str) -> Path:
    projects = profile / "projects"
    root = projects / key
    memory = root / "memory"
    git = root / ".git"
    files = ("durable.md", "recent.jsonl", ".compile_offset", ".compile_offset_context")
    if (
        any(p.is_symlink() for p in (projects, root, memory, git))
        or (git.exists() and not git.is_dir())
        or any((memory / name).is_symlink() for name in files)
    ):
        raise ValueError("Project memory cannot use redirected paths")
    return memory


def project_memory_dir(profile: Path, working_dir: str | Path) -> Path:
    """Derive a stable local key without publishing the checkout path."""
    root = project_root(working_dir)
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    return _safe_project_path(profile, key)


def prepare_project_memory(memory_dir: Path) -> None:
    """Only the runtime initializes stores. Status and discovery remain read-only."""
    for folder in (memory_dir.parent.parent, memory_dir.parent, memory_dir):
        folder.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)


def project_memory_dirs(
    profile: Path, *, on_error: Callable[[str, Exception], None] | None = None,
) -> Iterator[Path]:
    """Enumerate only scoped stores. Never compile unassigned legacy evidence."""
    projects = profile / "projects"
    try:
        index_mode = projects.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(index_mode):
        if on_error is not None:
            on_error("projects", NotADirectoryError("Invalid project memory index"))
        return
    for root in sorted(projects.iterdir()):
        if not _KEY.fullmatch(root.name):
            continue
        try:
            memory = _safe_project_path(profile, root.name)
            mode = memory.lstat().st_mode
        except FileNotFoundError:
            # A scoped project need not have a memory directory yet.
            continue
        except (ValueError, OSError) as exc:
            if on_error is not None:
                on_error(root.name, exc)
            elif isinstance(exc, OSError):
                raise
            continue
        if stat.S_ISDIR(mode):
            yield memory
        elif on_error is not None:
            on_error(root.name, NotADirectoryError("Invalid project memory directory"))


def is_project_root(root: Path) -> bool:
    return root.parent.name == "projects" and bool(_KEY.fullmatch(root.name))


def memory_directory_id(memory: Path) -> tuple[int, int]:
    """Identify an existing store without creating it or following a redirected leaf."""
    root = memory.parent
    if is_project_root(root) and _safe_project_path(root.parent.parent, root.name) != memory:
        raise ValueError("Unexpected project memory path")
    info = memory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError("Invalid memory directory")
    identity = info.st_dev, info.st_ino
    expected = _EXPECTED_STORE.get()
    if expected is not None and expected[0] == memory and expected[1] != identity:
        raise OSError("Project memory directory changed during maintenance")
    return identity


@contextmanager
def pin_memory_directory(memory: Path) -> Iterator[tuple[tuple[int, int], int | None]]:
    """Keep the original inode alive. Only the owner of this scope closes the fd."""
    identity = memory_directory_id(memory)
    if os.open not in os.supports_dir_fd:
        yield identity, None
        return
    fd = os.open(memory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != identity:
            raise OSError("Project memory directory changed while opening it")
        yield identity, fd
    finally:
        os.close(fd)


@contextmanager
def expect_memory_directory(memory: Path, identity: tuple[int, int]) -> Iterator[None]:
    """Carry the scan identity through asynchronous hooks without changing their ABI."""
    token = _EXPECTED_STORE.set((memory, identity))
    try:
        memory_directory_id(memory)
        yield
    finally:
        _EXPECTED_STORE.reset(token)


def context_root(memory_dir: Path) -> Path:
    """Context belongs to the profile. Standalone compiler roots remain supported."""
    root = memory_dir.parent
    return root.parent.parent if is_project_root(root) else root
