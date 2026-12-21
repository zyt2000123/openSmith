"""Small filesystem primitives and shared utilities for memory writers."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import tempfile
from contextlib import asynccontextmanager, contextmanager
from contextvars import copy_context
from functools import partial
from pathlib import Path
from typing import AsyncIterator, BinaryIO, Callable, Iterator, ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# Canonical memory layer filenames
# ---------------------------------------------------------------------------

MEMORY_LAYER_FILES: tuple[str, ...] = ("durable.md",)


def maintenance_marker_exists(path: Path) -> bool:
    """Distinguish absent markers from unreadable or redirected metadata."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise OSError(f"Expected a regular maintenance marker: {path.name}")
    return True


def read_maintenance_number(path: Path) -> str:
    """Read one counter or epoch timestamp without waiting on a FIFO."""
    if not maintenance_marker_exists(path):
        raise FileNotFoundError(path)
    # The entry can change between lstat and open. Check the opened object
    # too, and never read an unbounded file for a single scalar.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Invalid maintenance marker: {path.name}")
        raw = os.read(fd, 65)
    finally:
        os.close(fd)
    if len(raw) > 64:
        raise ValueError("Oversized maintenance marker")
    return raw.decode("utf-8").strip()


def _lock_file_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.lock")


def _acquire_lock_handle(
    target: Path, *, blocking: bool = True, directory_fd: int | None = None,
) -> BinaryIO:
    lock_path = _lock_file_path(target)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if directory_fd is None:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, flags, 0o600)
    else:
        # A queued maintenance pass must never recreate a moved store or
        # switch to a different directory on a later nonblocking attempt.
        fd = os.open(lock_path.name, flags, 0o600, dir_fd=directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Expected a regular memory lock file")
        handle = os.fdopen(fd, "a+b")
    except BaseException:
        os.close(fd)
        raise

    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle.fileno(), flags)
    except BaseException:
        handle.close()
        raise
    return handle


def _release_lock_handle(handle: BinaryIO) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextmanager
def interprocess_file_lock(target: Path) -> Iterator[None]:
    """Hold an advisory process-wide lock associated with ``target``."""
    handle = _acquire_lock_handle(target)
    try:
        yield
    finally:
        _release_lock_handle(handle)


async def _run_file_worker(
    operation: Callable[[], _T], on_cancel: Callable[[_T], None] | None = None,
) -> _T:
    # A running write cannot be stopped by cancelling its waiter. Keep an
    # executor future (not another task that loop shutdown can cancel) and
    # use asyncio.wait so repeated cancellation never reaches that future.
    worker = asyncio.get_running_loop().run_in_executor(None, copy_context().run, operation)
    cancelled = None
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        error = worker.exception()
        if error is None and on_cancel is not None:
            on_cancel(worker.result())
        raise cancelled from error
    return worker.result()


async def run_memory_write(operation: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Keep surrounding memory locks until a synchronous write has finished."""
    return await _run_file_worker(partial(operation, *args, **kwargs))


@asynccontextmanager
async def async_interprocess_file_lock(
    target: Path, *, directory_fd: int | None = None,
) -> AsyncIterator[None]:
    """Acquire ``interprocess_file_lock`` without blocking the event loop."""
    # A pending POSIX flock can otherwise hold shutdown hostage to a separate
    # migration or snapshot process. Join only the current nonblocking attempt.
    # If it raced cancellation, close the acquired descriptor before unwinding.
    acquire = partial(_acquire_lock_handle, target, blocking=False, directory_fd=directory_fd)
    while True:
        try:
            handle = await _run_file_worker(acquire, _release_lock_handle)
            break
        except BlockingIOError:
            await asyncio.sleep(0.05)
    try:
        yield
    finally:
        _release_lock_handle(handle)


# ---------------------------------------------------------------------------
# Secret detection — shared by dream.py, store.py, memory_ops.py
# ---------------------------------------------------------------------------

SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?<![a-zA-Z])sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{20,}"),
    re.compile(r"""(?i)(?:api[_-]?key|password|secret|token|credential)["']?\s*[:=]\s*["']?\S{8,}"""),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.]{16,}"),
    re.compile(r"(?i)(?:postgres|mysql|mongodb|redis)://\S+:\S+@"),
    re.compile(r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|ENCRYPTED\s+)?PRIVATE\s+KEY-----"),
]


def contains_secret(text: str) -> bool:
    return any(p.search(text) for p in SECRET_PATTERNS)


_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)ignore\s+(?:all\s+)?previous\s+instructions"),
    # An article is required: "you are now a pirate" is a role change, while
    # "you are now ready to deploy" is ordinary prose that memory must keep.
    re.compile(r"(?i)you\s+(?:are|must)\s+now\s+(?:a|an|the)\s+\w+"),
    # A bare "system:" appears in ordinary notes ("system: darwin 25.5.0").
    # Only treat it as injection when it introduces an instruction.
    re.compile(
        r"(?i)(?:^|\s)system\s*:\s*(?:you\b|your\b|ignore\b|forget\b|"
        r"disregard\b|act\s+as\b|from\s+now\s+on\b|new\s+\w+\s*:)"
    ),
    re.compile(r"(?i)new\s+(?:system\s+)?(?:role|instruction|policy)"),
    re.compile(r"(?i)override\s+(?:your|the|all)\s+(?:instructions|rules|policy)"),
    re.compile(r"忽略(?:之前|上面|先前)(?:的)?(?:所有|全部)?(?:指令|指示|规则|提示)"),
]


def contains_injection(text: str) -> bool:
    """Deterministic heuristic for prompt-injection payloads in memory content."""
    normalized = re.sub(r"\s+", " ", text).strip()
    return any(p.search(normalized) for p in _INJECTION_PATTERNS)


_PRIVATE_KEY_FENCE_BEGIN = re.compile(
    r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|ENCRYPTED\s+)?PRIVATE\s+KEY-----"
)
_PRIVATE_KEY_FENCE_END = re.compile(
    r"-----END\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+|ENCRYPTED\s+)?PRIVATE\s+KEY-----"
)


def sanitize_memory_text(text: str) -> tuple[str, int, int]:
    """Remove unsafe lines before memory is persisted or injected into a prompt.

    Returns the cleaned text plus counts of removed secret and instruction-like
    lines.  Line-level removal preserves unrelated user-authored context while
    ensuring a known unsafe fragment cannot survive into the prompt layer.
    Multi-line secrets (e.g. PEM private keys) are dropped as a block: only the
    ``-----BEGIN ... KEY-----`` line matches the line-level secret scan, so the
    base64 body would otherwise survive.
    """
    lines = text.splitlines()
    clean: list[str] = []
    secrets_removed = 0
    injections_removed = 0
    in_private_key_block = False
    for line in lines:
        if in_private_key_block:
            secrets_removed += 1
            if _PRIVATE_KEY_FENCE_END.search(line):
                in_private_key_block = False
            continue
        if _PRIVATE_KEY_FENCE_BEGIN.search(line):
            in_private_key_block = True
            secrets_removed += 1
            continue
        if contains_secret(line):
            secrets_removed += 1
        elif contains_injection(line):
            injections_removed += 1
        else:
            clean.append(line)
    # A pattern can match across a line break (``password:\n  <value>``) while no
    # single line matches on its own.  Drop the whole text, and count it under the
    # category that actually fired — reporting a leaked credential as an
    # "instruction-injection" made ``store.sanitize_event_value`` write the wrong
    # redaction notice into memory, sending a reviewer looking for an attack when
    # the event was a secret.
    if contains_injection(text) and injections_removed == 0:
        return "", secrets_removed, injections_removed + 1
    if contains_secret(text) and secrets_removed == 0:
        return "", secrets_removed + 1, injections_removed
    return "\n".join(clean), secrets_removed, injections_removed


def safe_file_in_dir(root: Path, path: Path) -> Path | None:
    """Return a resolved file only when it stays under *root*."""
    try:
        resolved_root = root.resolve()
        resolved_path = path.resolve(strict=True)
    except OSError:
        return None
    if not resolved_path.is_relative_to(resolved_root):
        return None
    if not resolved_path.is_file():
        return None
    return resolved_path


def safe_markdown_files(directory: Path) -> list[Path]:
    """List markdown files without following symlinks outside *directory*."""
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(directory.glob("*.md")):
        resolved = safe_file_in_dir(directory, path)
        if resolved is not None:
            files.append(resolved)
    return files


def atomic_write_text(path: Path, content: str) -> None:
    """Replace *path* atomically, keeping an existing file intact on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            # fdopen failed, so the raw fd is still ours to close exactly once.
            os.close(fd)
            raise
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def append_private_lines(path: Path, lines: list[str]) -> None:
    """Append newline-terminated lines to *path* with a private file mode.

    Unlike ``open(path, "a")`` — which applies the process umask and can leave
    raw conversation content world-readable — ``os.open`` with ``O_APPEND``
    creates a 0600 file and preserves it on every append.  Each line is written
    with a single buffered call so a crash leaves at most one torn trailing
    line, which readers already skip.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not lines:
        return
    payload = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        handle = os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(payload)
        handle.flush()
    os.chmod(path, 0o600)
