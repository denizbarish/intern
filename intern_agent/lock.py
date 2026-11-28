"""One writer at a time for a store: distill, and every command that rewrites lessons or rules.

``distill`` takes the lock without waiting (a second run has nothing to add); commands wait a little,
because distill may hold it for the length of an LLM call.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .fsutil import private_dir

try:
    import fcntl
except ImportError:  # Windows: no advisory locks; two writers can only duplicate work, never corrupt files
    fcntl = None


class Busy(RuntimeError):
    pass


@contextmanager
def locked(home: Path, wait: float = 0.0) -> Iterator[None]:
    private_dir(home)
    handle = (home / "distill.lock").open("a")
    try:
        if fcntl is not None:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise Busy("another intern process (distill) is writing; try again in a minute") from None
                    time.sleep(0.1)
        yield
    finally:
        handle.close()  # closing releases the lock
