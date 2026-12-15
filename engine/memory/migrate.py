"""Inspect or explicitly assign the old unscoped project memory to one checkout."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from common.projects import project_root

from ._files import (
    atomic_write_text,
    contains_injection,
    contains_secret,
    interprocess_file_lock,
)
from ._snapshot import snapshot_views
from .compile import _MEMORY_POLICY, _empty_view_document, _read_offset, _write_offset
from .maintenance import MemoryMaintenanceService
from .policy import validate_rendered_view
from .projects import prepare_project_memory, project_memory_dir


def _read(path: Path) -> str:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Unsafe memory file: {path.name}")
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _read_legacy(folder: Path) -> tuple[str, list[str], int]:
    if folder.is_symlink():
        raise ValueError("Legacy memory must be a local directory")
    durable = _read(folder / "durable.md")
    if durable:
        validate_rendered_view(_MEMORY_POLICY, "durable", durable)
    offset = _read_offset(folder) if durable else 0
    events = []
    consumed = 0
    for line_no, line in enumerate(
        _read(folder / "recent.jsonl").splitlines(), start=1
    ):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError(f"Invalid evidence at line {line_no}")
        # Uncertain ownership stays in the untouched source, including old
        # entries without a scope. Never replay old preferences as project work.
        if event.get("scope") == "project":
            events.append(line + "\n")
            consumed += int(line_no <= offset)
    for text in (durable, *events):
        if contains_secret(text) or contains_injection(text):
            raise ValueError("Legacy memory requires manual review before import")
    return durable, events, consumed


def import_legacy(
    profile: Path, project: Path, *, apply: bool = False
) -> dict[str, object]:
    """Assign a reviewed, single-project legacy profile. Preview never writes."""
    root = project_root(project)
    memory = project_memory_dir(profile, root)
    owner = profile / "projects" / ".legacy-owner"
    source = profile / "memory"
    durable, events, consumed = _read_legacy(source)
    empty = _empty_view_document(_MEMORY_POLICY, "durable")
    summary = {
        "project": str(root),
        "destination": str(memory),
        "project_events": len(events),
        "unconsumed": len(events) - consumed,
        "durable": bool(durable and durable != empty),
        "already_assigned": bool(_read(owner)),
        "applied": False,
    }
    if not apply:
        return summary
    if not summary["durable"] and not events:
        raise ValueError("No legacy project memory to import")
    key = memory.parent.name
    owner.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with interprocess_file_lock(owner):
        claimed = _read(owner)
        if claimed and claimed != key:
            raise ValueError(
                "Legacy memory has already been assigned to another checkout"
            )
        prepare_project_memory(memory)
        with (
            interprocess_file_lock(memory / ".maintenance"),
            interprocess_file_lock(memory / ".evidence"),
        ):
            target = memory / "durable.md"
            recent = memory / "recent.jsonl"
            document = durable or empty
            evidence = "".join(events)
            existing_doc, existing_log = _read(target), _read(recent)
            # If a previous import was interrupted it is safe to finish only
            # when every nonempty file equals the exact bytes being imported.
            if (
                existing_doc not in ("", empty)
                and (not claimed or existing_doc != document)
            ) or (existing_log and (not claimed or existing_log != evidence)):
                raise ValueError("Target already contains project memory")
            if (
                claimed
                and existing_doc == document
                and existing_log == evidence
                and _read(memory / ".imported")
            ):
                return summary
            if not claimed:
                snapshot_views(memory.parent, "memory: before legacy import")
                atomic_write_text(owner, key)
            atomic_write_text(target, document)
            atomic_write_text(recent, evidence)
            _write_offset(memory, consumed)
            _write_offset(memory, len(events), "context")
            if len(events) > consumed:
                MemoryMaintenanceService.request_compilation(memory)
            snapshot_views(memory.parent, "memory: imported legacy project")
            atomic_write_text(memory / ".imported", key)
            summary["applied"] = True
    return summary


def main() -> None:
    from common import config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project", type=Path, required=True, help="Reviewed destination checkout"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Copy project data once, preserving originals",
    )
    options = parser.parse_args()
    try:
        report = import_legacy(
            config.PATHS.agent_dir, options.project, apply=options.apply
        )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
