"""The joined host recording is listed in the run's own session manifest."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from murineshiftwork.namespace.manifest import (
    append_acquisition_to_session,
    init_session_manifest,
)

from murineshiftwork.hardware.host_observer import (
    end_host_observation,
    host_target,
    observe_host,
    peer_basename,
)

_SESSION = "m1__20260101_000000__npx"
_OE_REC = "m1__20260101_000005__ephys"
_RUN = "m1__20260101_000100__msw__sequence"
_TARGET = host_target("openephys", "oe-host.example")


def _info(status="RECORD", session=_SESSION, rec=_OE_REC):
    return SimpleNamespace(
        backend="openephys",
        session_name=session,
        subject="m1",
        parent_directory="D:/oe",
        extra={"oe_session_name": rec, "status": status},
    )


def _entries(container):
    data = yaml.safe_load((container / "session_manifest.yaml").read_text())
    return {a["basename"]: a for a in data["acquisitions"]}


class _Host:
    """A host plugin that answers with whatever ``_Host.now`` holds."""

    now = None
    made: list[dict] = []

    def __init__(self, **kwargs):
        _Host.made.append(kwargs)

    def attach(self, subject=None):
        if isinstance(_Host.now, Exception):
            raise _Host.now
        return _Host.now

    def start(self):
        pass

    def stop(self):
        pass


@pytest.fixture
def host(monkeypatch):
    ep = MagicMock()
    ep.name = "openephys"
    ep.load.return_value = _Host
    monkeypatch.setattr(
        "murineshiftwork.hardware.host_session.entry_points",
        lambda group: [ep] if group == "msw.host" else [],
    )
    _Host.now, _Host.made = None, []
    return _Host


@pytest.fixture
def container(tmp_path):
    c = tmp_path / "m1" / _SESSION
    c.mkdir(parents=True)
    init_session_manifest(c, _SESSION)
    append_acquisition_to_session(c, _RUN)
    return c


def test_peer_basename_is_the_recording_name():
    assert peer_basename(_info()) == _OE_REC
    assert peer_basename(_info(rec="")) == _SESSION


def test_observe_lists_the_recording_without_a_status(container):
    observe_host(container, _info(), observer=_RUN, url="oe-host.example")

    entry = _entries(container)[_OE_REC]
    assert entry["role"] == "observer"
    assert entry["status"] is None
    assert entry["location"] == "remote"
    assert entry["host"] == "oe-host.example"
    assert entry["path"] == f"D:/oe/m1/{_SESSION}/{_OE_REC}"
    [obs] = entry["observations"]
    assert obs["by"] == _RUN
    assert obs["until"] is None


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_info("RECORD"), "recording"),
        (_info("ACQUIRE"), "stopped"),
        (_info("RECORD", rec="m1__20260101_010000__ephys"), "stopped"),
        (None, "unknown"),
        (ConnectionError("down"), "unknown"),
    ],
)
def test_end_records_what_the_host_says(container, host, now, expected):
    observe_host(container, _info(), observer=_RUN, url="oe-host.example")
    host.now = now

    end_host_observation(container, _info(), observer=_RUN, target=_TARGET)

    [obs] = _entries(container)[_OE_REC]["observations"]
    assert obs["status"] == expected
    assert obs["until"]
    # the end check reads the GUI in any mode
    assert host.made == [{"url": "oe-host.example", "require_recording": False}]


def test_end_without_a_target_is_unknown(container):
    observe_host(container, _info(), observer=_RUN, url="")
    end_host_observation(container, _info(), observer=_RUN, target=None)
    [obs] = _entries(container)[_OE_REC]["observations"]
    assert obs["status"] == "unknown"


def test_bookkeeping_failure_never_raises(tmp_path, caplog):
    missing = tmp_path / "file-not-dir"
    missing.write_text("")
    observe_host(missing, _info(), observer=_RUN, url="x")
    end_host_observation(missing, _info(), observer=_RUN, target=None)
    assert "could not list the host recording" in caplog.text


def test_stale_recovery_leaves_the_observer_entry(container):
    from murineshiftwork.logic.session_lock import interrupt_running_acquisitions

    observe_host(container, _info(), observer=_RUN, url="oe-host.example")
    interrupt_running_acquisitions(container)

    entries = _entries(container)
    assert entries[_RUN]["status"] == "interrupted"
    assert entries[_OE_REC]["status"] is None


def test_a_joined_run_lists_and_closes_the_observation(tmp_path, host, monkeypatch):
    from murineshiftwork.hardware.bpod.sim import SimBpod
    from murineshiftwork.logic.task_process import TaskProcess, TaskRunner

    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config.read_log_config",
        lambda: {"log_url": ""},
    )

    class _Fine(TaskRunner):
        def run(self) -> None:
            pass

    sim = SimBpod()
    sim.open()
    tp = TaskProcess(
        serial_port_bpod=None,
        out_path=str(tmp_path / "data"),
        subject="m1",
        task="demo_task",
        auto_init=False,
        auto_start=False,
        require_bpod=False,
        bpod=sim,
        linked_to=_SESSION,
        host_session_info=_info(),
        host_session_target=_TARGET,
    )
    tp.task_runner = _Fine(bpod=sim)
    host.now = _info("RECORD")
    with tp:
        tp.run_task()
        tp.task_runner.join(timeout=5)

    container = tmp_path / "data" / "m1" / _SESSION
    entries = _entries(container)
    run = tp.session_paths["session_basename"]
    assert entries[run]["status"] == "complete"
    [obs] = entries[_OE_REC]["observations"]
    assert (obs["by"], obs["status"]) == (run, "recording")
    assert entries[_OE_REC]["status"] is None
