"""The operator's interrupt: Ctrl+C, a request to end the process, a closed console.

Python turns SIGINT into ``KeyboardInterrupt``, which every clean-stop path of a
run handles. Every other signal that asks the process to end takes that same
path, so the session is finalised (outcome, end push, manifest, lock):

- **POSIX:** SIGTERM (``kill``, a service manager) and SIGHUP (a closed terminal,
  a dropped ssh connection).
- **Windows:** the C runtime delivers Ctrl+Break, closing the console window,
  logoff and shutdown as SIGBREAK, whose default action ends the process at once.

Every handler set here covers all of these signals. A child process ignores only
the console signals (SIGINT, SIGHUP, SIGBREAK), which reach every process of the
console or terminal: its parent stops it, with SIGTERM when it must.

Not covered: SIGKILL, an out-of-memory kill (the kernel's, or a user-space killer
that sends SIGKILL) and power loss end the process with no Python code run. On
Windows, closing the console probably leaves the process too little time to
finish. In those cases the session is left ``running`` with a stale lock, and
only the next run on the setup recovers it: its stale-lock recovery marks the
acquisition ``interrupted``. That recovery does not do the end push and does not
apply the run's state updates.
"""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from typing import Any


def _signals(*names: str) -> tuple[int, ...]:
    return tuple(getattr(signal, n) for n in names if hasattr(signal, n))


#: Signals that reach every process of the console or terminal.
CONSOLE_SIGNALS: tuple[int, ...] = _signals("SIGINT", "SIGHUP", "SIGBREAK")

#: Signals that stop a run as Ctrl+C does. Windows keeps SIGTERM's default: the C
#: runtime raises it only from ``raise()``, never from another process.
INTERRUPT_SIGNALS: tuple[int, ...] = (
    _signals("SIGINT", "SIGBREAK")
    if os.name == "nt"
    else _signals("SIGINT", "SIGTERM", "SIGHUP")
)


def set_interrupt_handler(handler: Callable[..., Any] | int) -> None:
    """``handler`` for every interrupt signal (main thread only)."""
    for signum in INTERRUPT_SIGNALS:
        signal.signal(signum, handler)


def interrupts_raise() -> None:
    """Every interrupt raises ``KeyboardInterrupt``, as Ctrl+C does."""
    set_interrupt_handler(signal.default_int_handler)


def ignore_interrupts() -> None:
    """A child process leaves the console's interrupts to its parent.

    SIGTERM keeps its default action, so the parent can still end the child.
    """
    for signum in CONSOLE_SIGNALS:
        signal.signal(signum, signal.SIG_IGN)
