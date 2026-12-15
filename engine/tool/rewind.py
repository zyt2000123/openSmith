"""Build and apply the same conservative, byte-checked file restore plan."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from engine.safety.redaction import redact_secret_text

if TYPE_CHECKING:
    from .snapshot import FileCheckpointEntry

_MAX_DIFF_BYTES = 64 * 1024
_MAX_DIFF_CHARS = 4000


def fingerprint(path: Path) -> str:
    """Only hash ordinary files at their original physical location."""
    if not path.is_file() or path.resolve(strict=True) != path:
        raise OSError("File is missing, no longer regular, or redirected")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _lines(path: Path) -> list[str]:
    with path.open("rb") as stream:
        data = stream.read(_MAX_DIFF_BYTES + 1)
    if len(data) > _MAX_DIFF_BYTES or b"\x00" in data:
        raise ValueError("Preview omitted")
    return redact_secret_text(data.decode("utf-8")).splitlines()


@dataclass(frozen=True)
class FilePlan:
    entry: FileCheckpointEntry
    status: str
    reason: str = ""
    current: str = ""
    backup: Path | None = None
    original: str = ""

    def preview(self, *, include_diff: bool, forward: bool = False) -> dict:
        diff = ""
        if include_diff and self.current:
            try:
                before = _lines(Path(self.entry.path))
                after = _lines(self.backup) if self.backup else []
                source, target = "current", "restored" if self.backup else "/dev/null"
                if forward:
                    before, after = after, before
                    source, target = ("original" if self.backup else "/dev/null"), "current"
                lines = difflib.unified_diff(
                    before, after, fromfile=source, tofile=target, n=2, lineterm="",
                )
                diff = "\n".join(lines)
                if len(diff) > _MAX_DIFF_CHARS:
                    diff = diff[:_MAX_DIFF_CHARS] + "\n… (truncated)"
            except (OSError, ValueError):
                diff = "(binary, unavailable, or over 64 KiB)"
        return {
            "path": self.entry.path,
            "action": "restore" if self.entry.existed else "delete",
            "status": self.status,
            "reason": self.reason,
            "diff": diff,
        }

    def apply(self) -> str:
        """Stage copies beside the destination and recheck just before mutation."""
        path = Path(self.entry.path)
        if self.backup is None:
            if fingerprint(path) != self.current:
                return "conflict"
            path.unlink()
            return "deleted"
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            tmp = Path(staged.name)
        try:
            shutil.copy2(self.backup, tmp)
            if fingerprint(tmp) != self.original:
                return "failed"
            if fingerprint(path) != self.current:
                return "conflict"
            os.replace(tmp, path)
            return "restored"
        finally:
            tmp.unlink(missing_ok=True)


def inspect_file(entry: FileCheckpointEntry, backup_dir: Path, later: set[str]) -> FilePlan:
    if entry.path in later:
        return FilePlan(entry, "conflict", "Undo the newer checkpoint first")
    try:
        current = fingerprint(Path(entry.path))
    except (OSError, RuntimeError):
        return FilePlan(entry, "conflict", "Missing, unreadable or redirected path")

    backup, original = None, ""
    if entry.existed:
        if not entry.backup_name or Path(entry.backup_name).name != entry.backup_name:
            return FilePlan(entry, "failed", "Invalid backup")
        backup = backup_dir / entry.backup_name
        try:
            original = fingerprint(backup)
        except (OSError, RuntimeError):
            return FilePlan(entry, "failed", "Backup unavailable")
        if entry.backup_sha256 and original != entry.backup_sha256:
            return FilePlan(entry, "failed", "Backup changed")

    status, reason = "ready", ""
    if entry.post_sha256 is None:
        status, reason = "legacy", "No original write fingerprint"
    elif not entry.post_sha256:
        status, reason = "conflict", "Write was not confirmed"
    elif entry.post_sha256 != current:
        status, reason = "conflict", "Edited since this write"
    return FilePlan(entry, status, reason, current, backup, original)


def preview_token(session_id: str, run_id: str, plans: list[FilePlan]) -> str:
    """Bind consent to the observed files, including legacy postimages."""
    payload = [session_id, run_id, [
        (p.entry.to_dict(), p.status, p.current, p.original) for p in plans
    ]]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
