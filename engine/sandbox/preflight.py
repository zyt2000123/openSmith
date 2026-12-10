"""Cross-platform multi-root hardlink preflight.

Path-based sandbox profiles (Seatbelt SBPL regexes and bwrap bind mounts)
cannot distinguish a hardlink alias from an ordinary file.  Before invoking a
sandboxed command, this preflight inspects every writable root and fails closed
if any regular file with ``st_nlink > 1`` either:

1. Shares an inode with a protected path (`.env`, `.git/...`, credential dirs,
   or a non-delegable write root), or
2. Has more hardlinks than are accounted for across the sandbox's own writable
   roots (meaning at least one link reaches outside the sandbox boundary).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .policy import is_hardlink_protected_path


_MAX_SCAN_VISITS = 1_000_000
_INSPECTION_ERROR = "sandbox protected-path preflight could not inspect workspace"


@dataclass
class _InodeLinks:
    declared: int
    sample: Path
    entries: set[tuple[int, int, str]] = field(default_factory=set)
    workspace: bool = False


@contextmanager
def _scan_directory(path: Path):
    # Obtain identity and entries from the same opened directory.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parent = os.fstat(fd)
        with os.scandir(fd) as entries:
            yield (parent.st_dev, parent.st_ino), entries
    finally:
        os.close(fd)


def _is_under_non_delegable(path: Path, non_delegable: tuple[Path, ...]) -> bool:
    if not non_delegable:
        return False
    folded_path = Path(str(path).lower())
    for root in non_delegable:
        try:
            if folded_path.is_relative_to(Path(str(root).lower())):
                return True
        except ValueError:
            continue
    return False


def compute_roots_fingerprint(roots: tuple[Path, ...]) -> str | None:
    """Cheap digest of directory layouts across ``roots``.

    Returns ``None`` when any directory cannot be inspected, so callers
    recompute the path list. This digest does not cover file metadata.
    """
    digest = hashlib.sha256()
    for base in roots:
        pending = [str(base)]
        while pending:
            current = pending.pop()
            try:
                metadata = os.lstat(current)
            except OSError:
                return None
            digest.update(os.fsencode(current))
            digest.update(str(metadata.st_mtime_ns).encode("ascii"))
            digest.update(str(metadata.st_ctime_ns).encode("ascii"))
            digest.update(str(metadata.st_size).encode("ascii"))
            try:
                with os.scandir(current) as entries:
                    child_dirs = sorted(
                        entry.path
                        for entry in entries
                        if entry.is_dir(follow_symlinks=False)
                    )
            except OSError:
                return None
            pending.extend(child_dirs)
    return digest.hexdigest()


def check_hardlinks(
    roots: tuple[Path, ...],
    non_delegable_write_paths: tuple[Path, ...] = (),
    *,
    cache_roots: tuple[Path, ...] = (),
    runtime_secret_paths: tuple[Path, ...] = (),
) -> str | None:
    """Inspect all writable ``roots`` (and ``cache_roots``) for unsafe hardlink aliases.

    Workspace roots (``roots``) enforce both protected-path aliasing and the
    unaccounted external-link invariant (``st_nlink > seen_aliases``).  Package
    ``cache_roots`` (e.g. ``~/.cache/uv``, pnpm store) legitimately share
    content-addressed hardlinks with other projects' virtual environments, so
    for cache-only inodes we check against protected paths, runtime secrets,
    and non-delegable write roots without false-positiving on cross-repo cache
    links.
    """
    seen: dict[tuple[int, int], _InodeLinks] = {}
    unique_workspace_roots: list[Path] = []
    for root in roots:
        if root not in unique_workspace_roots:
            unique_workspace_roots.append(root)
    unique_cache_roots: list[Path] = []
    for root in cache_roots:
        if root not in unique_workspace_roots and root not in unique_cache_roots:
            unique_cache_roots.append(root)

    protected_identities: set[tuple[int, int]] = set()
    for secret_path in runtime_secret_paths:
        try:
            st = os.lstat(secret_path)
            if stat.S_ISREG(st.st_mode):
                protected_identities.add((st.st_dev, st.st_ino))
        except FileNotFoundError:
            continue
        except OSError:
            return _INSPECTION_ERROR

    scan_plan = [
        *((root, False) for root in unique_workspace_roots),
        *((root, True) for root in unique_cache_roots),
    ]
    total_roots = len(scan_plan)
    visits = 0

    for base, is_cache in scan_plan:
        pending = [base]
        while pending:
            current = pending.pop()
            try:
                visits += 1
                if visits > _MAX_SCAN_VISITS:
                    return _INSPECTION_ERROR
                with _scan_directory(current) as (parent, entries):
                    for entry in entries:
                        visits += 1
                        if visits > _MAX_SCAN_VISITS:
                            return _INSPECTION_ERROR
                        metadata = entry.stat(follow_symlinks=False)
                        mode = metadata.st_mode
                        if stat.S_ISLNK(mode):
                            continue
                        if stat.S_ISDIR(mode):
                            pending.append(current / entry.name)
                            continue
                        if not stat.S_ISREG(mode) or metadata.st_nlink <= 1:
                            continue
                        full_path = current / entry.name
                        relative = full_path.relative_to(base)
                        key = (metadata.st_dev, metadata.st_ino)
                        sample = relative if total_roots == 1 else full_path
                        if key in protected_identities:
                            return (
                                "sandbox refuses files with hard links to a protected path "
                                f"(runtime secret): {sample}"
                            )
                        if is_hardlink_protected_path(relative) or _is_under_non_delegable(
                            full_path, non_delegable_write_paths
                        ):
                            return f"sandbox refuses files with hard links to a protected path ({relative}): {sample}"
                        links = seen.get(key)
                        if links is None:
                            links = seen[key] = _InodeLinks(metadata.st_nlink, sample)
                        links.entries.add((*parent, entry.name))
                        links.workspace |= not is_cache
                        if links.declared != metadata.st_nlink or len(links.entries) > links.declared:
                            return _INSPECTION_ERROR
            except OSError:
                return _INSPECTION_ERROR

    for links in seen.values():
        if links.workspace and links.declared > len(links.entries):
            return (
                "sandbox refuses files with hard links reaching outside the "
                f"workspace: {links.sample} (copy the file, or re-create it "
                "without hard links, to run shell here)"
            )
    return None


class HardlinkPreflightCache:
    """Compatibility wrapper. Directory metadata cannot attest file link counts."""

    def clear(self) -> None:
        """No retained result to clear."""

    def check(
        self,
        roots: Iterable[Path],
        non_delegable_write_paths: Iterable[Path] = (),
        *,
        walk_fn=None,
    ) -> str | None:
        if walk_fn is not None:
            return walk_fn()
        return check_hardlinks(tuple(roots), tuple(non_delegable_write_paths))


__all__ = (
    "HardlinkPreflightCache",
    "check_hardlinks",
    "compute_roots_fingerprint",
)
