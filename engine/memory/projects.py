"""Physical storage boundaries for Smith's two rendered memory views."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from pathlib import Path

from common.paths import PRIVATE_DIR_MODE
from common.projects import project_root

_KEY = re.compile("[0-9a-f]{64}")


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


def project_memory_dirs(profile: Path) -> Iterator[Path]:
    """Enumerate only scoped stores. Never compile unassigned legacy evidence."""
    projects = profile / "projects"
    if projects.is_symlink() or not projects.is_dir():
        return
    for root in sorted(projects.iterdir()):
        if not _KEY.fullmatch(root.name):
            continue
        try:
            memory = _safe_project_path(profile, root.name)
        except ValueError:
            continue
        if memory.is_dir():
            yield memory


def is_project_root(root: Path) -> bool:
    return root.parent.name == "projects" and bool(_KEY.fullmatch(root.name))


def context_root(memory_dir: Path) -> Path:
    """Context belongs to the profile. Standalone compiler roots remain supported."""
    root = memory_dir.parent
    return root.parent.parent if is_project_root(root) else root
