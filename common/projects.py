"""A shared project boundary for instructions, memory and run discovery."""

from __future__ import annotations

from pathlib import Path


def project_root(working_dir: str | Path) -> Path:
    """Use the nearest Git checkout, including a worktree's .git file.

    Outside Git, a .smith directory can anchor a tree. Unmarked directories
    stand alone, so sibling projects never inherit a common home by accident.
    """
    start = Path(working_dir).expanduser().resolve(strict=True)
    if not start.is_dir():
        raise NotADirectoryError(str(start))
    marker = None
    for path in (start, *start.parents):
        if (path / ".git").exists():
            return path
        smith = path / ".smith"
        if marker is None and smith.is_dir() and not smith.is_symlink():
            marker = path
    return marker or start
