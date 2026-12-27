"""The operator's interrupt: Ctrl+C, and on Windows Ctrl+Break and closing the console.

Python turns SIGINT into ``KeyboardInterrupt``, which every clean-stop path of a
run handles. On Windows the C runtime delivers Ctrl+Break, closing the console
window, logoff and shutdown as SIGBREAK, whose default action ends the process
at once: no end of session, no end push, the lock and the manifest left
behind. Every handler set here covers both signals, so all of them take the
Ctrl+C path. (Closing the console leaves the process a few seconds; the stop
starts there, and the next run's stale-lock recovery covers what it cannot
finish.)
"""

from __future__ import annotations

import signal
from collections.abc import Callable
from typing import Any

INTERRUPT_SIGNALS: tuple[int, ...] = (signal.SIGINT,) + (
    (signal.SIGBREAK,) if hasattr(signal, "SIGBREAK") else ()
)


def set_interrupt_handler(handler: Callable[..., Any] | int) -> None:
    """``handler`` for every interrupt signal (main thread only)."""
    for signum in INTERRUPT_SIGNALS:
        signal.signal(signum, handler)


def interrupts_raise() -> None:
    """Every interrupt raises ``KeyboardInterrupt``, as Ctrl+C does."""
    set_interrupt_handler(signal.default_int_handler)


def ignore_interrupts() -> None:
    """A child process leaves the interrupt to its parent."""
    set_interrupt_handler(signal.SIG_IGN)
