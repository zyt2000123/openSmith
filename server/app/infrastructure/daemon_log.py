"""Bound both streams of the single daemon worker, independently of asyncio."""
from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from typing import BinaryIO

_Open = Callable[[str], BinaryIO]
_NAME = "server.log"


def _rotate(root: Path, files: int) -> None:
    for index in range(files - 1, 0, -1):
        source = root / (_NAME if index == 1 else f"{_NAME}.{index - 1}")
        if not source.is_symlink() and source.is_file():
            source.replace(root / f"{_NAME}.{index}")


def write_rotating(
    root: Path, open_private: _Open, chunks: Iterable[bytes], *,
    max_bytes: int = 10 * 1024 * 1024, files: int = 5,
) -> None:
    """Split even a single long line and keep the tail of a legacy oversized log."""
    if max_bytes <= 0 or files < 2:
        raise ValueError("Invalid log rotation bounds")
    log = open_private(_NAME)
    try:
        if log.tell() > max_bytes:
            log.seek(-max_bytes, os.SEEK_END)
            tail = log.read(max_bytes)
            log.truncate(0)
            log.seek(0)
            log.write(tail)
        for chunk in chunks:
            remaining = memoryview(chunk)
            while remaining:
                capacity = max_bytes - log.tell()
                if capacity <= 0:
                    log.close()
                    _rotate(root, files)
                    log = open_private(_NAME)
                    capacity = max_bytes
                count = log.write(remaining[:capacity])
                if not count:
                    raise OSError("Cannot append to daemon log")
                remaining = remaining[count:]
    finally:
        log.close()


def drain_output(
    root: Path, open_private: _Open, chunks: Iterable[bytes], *,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Keep consuming during a storage outage without spinning or buffering."""
    source = iter(chunks)
    retry_at = None
    for chunk in source:
        if retry_at is not None and clock() < retry_at:
            continue
        prefix = () if retry_at is None else (b"\n[Smith] Log storage recovered; some output was lost.\n",)
        try:
            # The writer keeps its descriptor until EOF or an error. After a
            # failure resume at the next available chunk, never replay bytes.
            write_rotating(root, open_private, chain(prefix, (chunk,), source))
            return
        except (OSError, RuntimeError):
            retry_at = clock() + 1.0


@contextmanager
def capture_output(root: Path, open_private: _Open) -> Iterator[None]:
    reader, writer = os.pipe()

    def drain() -> None:
        with os.fdopen(reader, "rb", buffering=0) as stream:
            drain_output(root, open_private, iter(lambda: stream.read(65536), b""))

    thread = threading.Thread(target=drain, name="smith-log", daemon=True)
    thread.start()
    saved = [os.dup(fd) for fd in (1, 2)]
    try:
        os.dup2(writer, 1)
        os.dup2(writer, 2)
        os.close(writer)
        yield
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            for fd, previous in enumerate(saved, 1):
                os.dup2(previous, fd)
                os.close(previous)
            thread.join(timeout=2)
