"""Every signal that asks a run to end takes the Ctrl+C path."""

from __future__ import annotations

import os
import signal

import pytest

from murineshiftwork.logic import interrupts


@pytest.fixture
def restore():
    signals = set(interrupts.INTERRUPT_SIGNALS) | set(interrupts.CONSOLE_SIGNALS)
    saved = {s: signal.getsignal(s) for s in signals}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


def test_sigbreak_is_an_interrupt_where_it_exists():
    assert signal.SIGINT in interrupts.INTERRUPT_SIGNALS
    assert (
        getattr(signal, "SIGBREAK", None) in interrupts.INTERRUPT_SIGNALS
    ) == hasattr(signal, "SIGBREAK")


def test_every_interrupt_gets_the_handler(restore, monkeypatch):
    set_to: dict = {}
    monkeypatch.setattr(interrupts, "INTERRUPT_SIGNALS", (signal.SIGINT, 21))
    monkeypatch.setattr(interrupts, "CONSOLE_SIGNALS", (signal.SIGINT, 21))
    monkeypatch.setattr(signal, "signal", lambda s, h: set_to.__setitem__(s, h))
    interrupts.interrupts_raise()
    assert set_to == {
        signal.SIGINT: signal.default_int_handler,
        21: signal.default_int_handler,
    }
    interrupts.ignore_interrupts()
    assert set(set_to.values()) == {signal.SIG_IGN}


def test_an_interrupt_raises_keyboard_interrupt(restore):
    interrupts.interrupts_raise()
    with pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signal.SIGINT)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_sigterm_and_sighup_are_interrupts_on_posix(restore):
    assert {signal.SIGTERM, signal.SIGHUP} <= set(interrupts.INTERRUPT_SIGNALS)
    interrupts.interrupts_raise()
    for signum in (signal.SIGTERM, signal.SIGHUP):
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signum)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_a_child_ignores_the_console_but_can_be_terminated(restore):
    interrupts.ignore_interrupts()
    assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    assert signal.SIGTERM not in interrupts.CONSOLE_SIGNALS
