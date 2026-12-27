"""Ctrl+Break and closing the console stop a run as Ctrl+C does (Windows)."""

from __future__ import annotations

import signal

import pytest

from murineshiftwork.logic import interrupts


@pytest.fixture
def restore():
    saved = {s: signal.getsignal(s) for s in interrupts.INTERRUPT_SIGNALS}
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
