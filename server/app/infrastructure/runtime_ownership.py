"""Exclude overlapping Smith server lifetimes, independently of the TCP port."""
from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from common.paths import _ensure_private_dir


class RuntimeBusy(RuntimeError):
    """Another server is responsible for this data directory."""


@contextmanager
def claim_directory(directory: Path) -> Iterator[None]:
    # Lock the actual directory, not a replaceable PID or metadata file. Each
    # contender opens a fresh descriptor. Close (also on process exit) releases it.
    _ensure_private_dir(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeBusy(
                'Another Smith server already owns this data directory. '
                'Close its shell or check smith daemon status before restarting.'
            ) from exc
        yield
    finally:
        os.close(fd)


_T = TypeVar("_T")


async def finish_cleanup(operation: Coroutine[Any, Any, _T]) -> _T:
    """Join one cleanup even under repeated cancellation before releasing ownership."""
    # Shield alone detaches the waiter on cancellation. Keep the task, wait for
    # its result, then propagate the caller's cancellation or the cleanup error.
    cleanup = asyncio.create_task(operation)
    interrupted = None
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as exc:
            interrupted = exc
    result = cleanup.result()
    if interrupted is not None:
        raise interrupted
    return result
