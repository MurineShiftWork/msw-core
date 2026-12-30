"""CLI handlers called directly: exit codes, files written and error paths.

The parser tests only check that a command line maps to a handler; these run the handler on a
temporary tree with the hardware and the machine-local config replaced.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
import yaml

from murineshiftwork.cli import post
from murineshiftwork.cli.post import run_post_clean
from murineshiftwork.cli.tasks import run_tasks_defaults
from murineshiftwork.logic.session_lock import lock_path


@pytest.fixture
def machine_cfg(tmp_path, monkeypatch):
    """Redirect the machine-local config away from the user's home and clear env layers."""
    path = tmp_path / "home" / "msw_machine.yaml"
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config._MACHINE_CONFIG_FILE", path
    )
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config._HISTORICAL_DEFAULT",
        tmp_path / "no_such_default",
    )
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    return path


# post clean


def _csv(path: Path, rows: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(r + "\n" for r in rows))
    return path


def test_post_clean_removes_event_rows_and_backs_up(tmp_path):
    f = _csv(tmp_path / "s1" / "a.msw.csv", ["t,Port1", "t,Port4", "t,Port2"])
    untouched = _csv(tmp_path / "s2" / "b.msw.csv", ["t,Port1"])
    run_post_clean(data_dir=str(tmp_path))
    assert f.read_text() == "t,Port1\nt,Port2\n"
    assert untouched.read_text() == "t,Port1\n"
    backups = list(tmp_path.rglob("*.bak.*"))
    assert len(backups) == 1  # only the modified file is backed up
    assert backups[0].read_text() == "t,Port1\nt,Port4\nt,Port2\n"


def test_post_clean_dry_run_changes_nothing(tmp_path):
    f = _csv(tmp_path / "a.msw.csv", ["t,Port4"])
    run_post_clean(data_dir=str(tmp_path), dry_run=True)
    assert f.read_text() == "t,Port4\n"
    assert list(tmp_path.rglob("*.bak.*")) == []


def test_post_clean_custom_event(tmp_path):
    f = _csv(tmp_path / "a.msw.csv", ["t,Port4", "t,Port7"])
    run_post_clean(data_dir=str(tmp_path), event="Port7")
    assert f.read_text() == "t,Port4\n"


def test_post_clean_missing_data_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="data-dir not found"):
        run_post_clean(data_dir=str(tmp_path / "absent"))


def test_post_clean_ignores_other_files(tmp_path):
    other = _csv(tmp_path / "a.csv", ["t,Port4"])
    run_post_clean(data_dir=str(tmp_path))
    assert other.read_text() == "t,Port4\n"


# post run was removed


# post clean and the setup lock


def _session_csv(tmp_path, setup="rig"):
    csv = _csv(tmp_path / "s" / "a.msw.csv", ["t,Port1", "t,Port4"])
    (tmp_path / "s" / "a.msw.session.yaml").write_text(
        yaml.safe_dump({"process": {"setup": setup}})
    )
    return csv


def _lock(setup, pid, host=None):
    path = lock_path(setup)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"pid": pid, "host": host or socket.gethostname()}))


def test_post_clean_refuses_a_live_lock(tmp_path):
    f = _session_csv(tmp_path)
    _lock("rig", os.getppid())  # a live process on this host that is not this one
    with pytest.raises(SystemExit, match="'rig'.*held by a running session"):
        run_post_clean(data_dir=str(tmp_path))
    assert f.read_text() == "t,Port1\nt,Port4\n"
    assert list(tmp_path.rglob("*.bak.*")) == []


def test_post_clean_dry_run_reports_a_live_lock(tmp_path):
    _session_csv(tmp_path)
    _lock("rig", os.getppid())
    with pytest.raises(SystemExit, match="refused"):
        run_post_clean(data_dir=str(tmp_path), dry_run=True)


def test_post_clean_ignores_a_stale_lock(tmp_path):
    f = _session_csv(tmp_path)
    _lock("rig", 999999)
    run_post_clean(data_dir=str(tmp_path))
    assert f.read_text() == "t,Port1\n"


def test_post_clean_ignores_a_lock_of_another_setup(tmp_path):
    f = _session_csv(tmp_path)
    _lock("other", os.getppid())
    run_post_clean(data_dir=str(tmp_path))
    assert f.read_text() == "t,Port1\n"


def test_post_clean_without_a_lock(tmp_path):
    f = _session_csv(tmp_path)
    run_post_clean(data_dir=str(tmp_path))
    assert f.read_text() == "t,Port1\n"


# post run


def test_post_run_subcommand_is_gone():
    import argparse

    from murineshiftwork.cli.parser import make_subparser_post

    root = argparse.ArgumentParser()
    make_subparser_post(root.add_subparsers())
    with pytest.raises(SystemExit):
        root.parse_args(["post", "run"])
    assert not hasattr(post, "run_post_run")


# tasks defaults


def test_tasks_defaults_prints_bundled_yaml(fake_tasks, capsys):
    run_tasks_defaults(task="demo_sequence")
    out = capsys.readouterr().out
    assert out.startswith("# demo_sequence")
    assert "iti: 1.0" in out


def test_tasks_defaults_without_name_exits_1(fake_tasks, capsys):
    with pytest.raises(SystemExit) as info:
        run_tasks_defaults()
    assert info.value.code == 1
    assert "task name required" in capsys.readouterr().err


def test_tasks_defaults_unknown_task_exits_1_and_lists(fake_tasks, capsys):
    with pytest.raises(SystemExit) as info:
        run_tasks_defaults(task="zzz_none")
    assert info.value.code == 1
    assert "demo_sequence" in capsys.readouterr().err


def test_tasks_defaults_task_without_yaml_exits_1(fake_tasks, capsys):
    (fake_tasks["demo_sequence"] / "task.yaml").unlink()
    with pytest.raises(SystemExit) as info:
        run_tasks_defaults(task="demo_sequence")
    assert info.value.code == 1
    assert "no task.v3.yaml or task.yaml" in capsys.readouterr().err
