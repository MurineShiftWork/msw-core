"""A child started by multiprocessing ends when its parent is killed."""

from __future__ import annotations

import multiprocessing as mp
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from murineshiftwork.logic import parent_watch


def test_not_a_child_starts_no_watch() -> None:
    assert parent_watch.exit_with_parent("x") is False


def _grandchild(pid_file: str) -> None:
    parent_watch.exit_with_parent("grandchild")
    Path(pid_file).write_text(str(os.getpid()))
    time.sleep(60)


def _child(pid_file: str) -> None:
    ctx = mp.get_context("spawn")
    ctx.Process(target=_grandchild, args=(pid_file,)).start()
    time.sleep(60)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="kills by POSIX signal")
def test_a_child_exits_when_its_parent_is_killed(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    ctx = mp.get_context("spawn")
    parent = ctx.Process(target=_child, args=(str(pid_file),))
    parent.start()
    for _ in range(300):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    grandchild = int(pid_file.read_text())
    assert _alive(grandchild)
    assert parent.pid is not None
    os.kill(parent.pid, signal.SIGKILL)  # no clean exit: the parent is gone
    parent.join(5)
    for _ in range(100):
        if not _alive(grandchild):
            break
        time.sleep(0.05)
    assert not _alive(grandchild)
