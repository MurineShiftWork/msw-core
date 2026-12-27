"""End a child process when the process that started it dies.

A ``multiprocessing`` child outlives a parent that is killed (``taskkill``,
Ctrl-Break, a crash): ``daemon=True`` only ends children on a clean exit, and
Windows has no parent-death signal. A child left running holds its queues, the
console pipe and its devices (the sound card) until someone finds it.

:func:`exit_with_parent` starts a thread in the child that waits on the parent's
sentinel (``multiprocessing.parent_process()``; a process handle on Windows, a
pipe on POSIX) and ends the child with ``os._exit`` when it fires. A clean
shutdown never reaches it: the parent stops its children before it exits.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import threading
from multiprocessing.connection import wait

log = logging.getLogger(__name__)

#: exit code of a child that ended because its parent died
EXIT_PARENT_GONE = 3


def exit_with_parent(name: str) -> bool:
    """Watch the parent from a daemon thread; exit when it is gone.

    Returns:
        Whether a watch started (False in a process that is not a child).
    """
    parent = multiprocessing.parent_process()
    if parent is None or parent.sentinel is None:
        return False
    sentinel = parent.sentinel

    def watch() -> None:
        wait([sentinel])
        log.warning("%s: the process that started it is gone; exiting", name)
        os._exit(EXIT_PARENT_GONE)

    threading.Thread(target=watch, name=f"{name}-parent-watch", daemon=True).start()
    return True
