"""Small cross-platform non-blocking file-lock helper for stream watchers."""

from __future__ import annotations

import os
from typing import TextIO


def acquire_nonblocking(handle: TextIO) -> None:
    """Acquire one byte in *handle* or raise BlockingIOError."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc
        return
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

