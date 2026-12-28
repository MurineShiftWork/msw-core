"""A session that started always ends: outcome, post-task hooks, finalised manifest."""

from __future__ import annotations

import os
import signal
from types import SimpleNamespace

import pytest
import yaml
from murineshiftwork.namespace import msw_file

from murineshiftwork.hardware.bpod import BpodConnectionError
from murineshiftwork.hooks import SessionAbortError
from murineshiftwork.logic import interrupts
from murineshiftwork.logic import task_process as tpm
from murineshiftwork.logic.task_process import TaskProcess, TaskRunner

CALLS: list[str] = []


class Fatal:
    fatal = True

    def pre_run(self, ctx):
        raise RuntimeError("acquisition system not recording")

    def post_run(self, ctx):
        pass


class Push:
    def pre_run(self, ctx):
        pass

    def post_run(self, ctx):
        CALLS.append("push")
        ctx.output["push"] = {"end": {"ok": True}}


class InterruptedPush:
    def pre_run(self, ctx):
        pass

    def post_run(self, ctx):
        CALLS.append("interrupted push")
        raise KeyboardInterrupt  # the operator presses Ctrl+C during the end push


def _hooks(pre=(), post=()):
    paths = lambda names: [f"{__name__}.{n}" for n in names]  # noqa: E731
    return SimpleNamespace(
        setup=SimpleNamespace(
            hooks=SimpleNamespace(pre_task=paths(pre), post_task=paths(post))
        )
    )


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config.read_log_config",
        lambda: {"log_url": ""},
    )
    saved = {s: signal.getsignal(s) for s in interrupts.INTERRUPT_SIGNALS}
    CALLS.clear()
    yield
    for s, h in saved.items():
        signal.signal(s, h)


def _status(tmp_path) -> str:
    (manifest,) = (tmp_path / "data").rglob("session_manifest.yaml")
    (entry,) = yaml.safe_load(manifest.read_text())["acquisitions"]
    return entry["status"]


def _session_yaml(tmp_path) -> dict:
    (path,) = (tmp_path / "data").rglob("*.msw.session.yaml")
    return yaml.safe_load(path.read_text())


def _process(tmp_path, **kw):
    return TaskProcess(
        out_path=str(tmp_path / "data"),
        subject="_test_subject",
        task="demo_task",
        require_bpod=False,
        auto_start=False,
        **kw,
    )


def test_a_fatal_pre_hook_ends_the_session_aborted(tmp_path):
    with pytest.raises(SessionAbortError):
        _process(tmp_path, execution_config=_hooks(pre=["Fatal"], post=["Push"]))
    assert _status(tmp_path) == "aborted"
    data = _session_yaml(tmp_path)
    assert (data["outcome"]["result"], data["outcome"]["exit_code"]) == ("aborted", 1)
    assert CALLS == ["push"]  # the end push happens
    assert data["hook_output"]["push"]["end"]["ok"] is True
    assert data["process"]["task"] == "demo_task"


def test_a_device_failure_ends_the_session_aborted(tmp_path):
    with pytest.raises(BpodConnectionError):
        TaskProcess(
            out_path=str(tmp_path / "data"),
            subject="_test_subject",
            task="demo_task",
            require_bpod=True,
            auto_start=False,
            execution_config=_hooks(post=["Push"]),
        )
    assert _status(tmp_path) == "aborted"
    assert _session_yaml(tmp_path)["outcome"]["exit_code"] == 1
    assert CALLS == ["push"]


class StartPush:
    def pre_run(self, ctx):
        CALLS.append("start push")

    def post_run(self, ctx):
        pass


class WrongPortDevice:
    """A device on a serial port that is there but is not the device."""

    name = "bpod"

    def __init__(self, fail_in: str, exc: Exception) -> None:
        self.fail_in, self.exc = fail_in, exc

    def preflight(self):
        if self.fail_in == "preflight":
            raise self.exc

    def connect(self):
        if self.fail_in == "connect":
            raise self.exc

    def disconnect(self):
        CALLS.append("disconnect")


@pytest.mark.parametrize(
    ("fail_in", "exc"),
    [
        ("connect", RuntimeError("no Bpod answered on the port")),
        ("preflight", ValueError("bpod serial port not accessible")),
        ("connect", OSError("could not open port")),
    ],
    ids=["connect", "preflight", "serial"],
)
def test_a_device_open_failure_ends_the_session_aborted_with_the_end_push(
    tmp_path, fail_in, exc
):
    with pytest.raises(BpodConnectionError):
        TaskProcess(
            out_path=str(tmp_path / "data"),
            subject="_test_subject",
            task="demo_task",
            require_bpod=True,
            auto_start=False,
            device_list=[WrongPortDevice(fail_in, exc)],
            execution_config=_hooks(pre=["StartPush"], post=["Push"]),
        )
    assert _status(tmp_path) == "aborted"  # the manifest is finalised
    data = _session_yaml(tmp_path)
    assert data["outcome"]["status"] == "aborted"
    assert (data["outcome"]["result"], data["outcome"]["exit_code"]) == ("aborted", 1)
    assert data["hook_output"]["push"]["end"]["ok"] is True
    # the pre-task hooks run after the devices open: no start push, only the end push
    assert CALLS == ["push"]


def test_a_failed_start_ends_the_host_observation_and_the_recorder(
    tmp_path, monkeypatch
):
    ended: list[str] = []
    monkeypatch.setattr(
        "murineshiftwork.hardware.host_observer.observe_host", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "murineshiftwork.hardware.host_observer.end_host_observation",
        lambda *a, **k: ended.append("host"),
    )

    class _Recorder:
        def finish(self):
            ended.append("state")
            return {}

    monkeypatch.setattr("murineshiftwork.logic.state_v3._ACTIVE", _Recorder())

    def _broken_records(*a, **k):
        raise RuntimeError("records not written")

    monkeypatch.setattr("murineshiftwork.logic.run_v3.write_records", _broken_records)
    with pytest.raises(RuntimeError, match="records not written"):
        _process(
            tmp_path,
            host_session_info=SimpleNamespace(),
            v3_prepared=SimpleNamespace(run=SimpleNamespace(run_id="r-1")),
        )
    assert ended == ["state", "host"]
    assert _status(tmp_path) == "aborted"


def test_an_interrupt_in_a_post_hook_skips_no_later_step(tmp_path, monkeypatch):
    ended: list[str] = []
    monkeypatch.setattr(
        "murineshiftwork.hardware.host_observer.observe_host", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "murineshiftwork.hardware.host_observer.end_host_observation",
        lambda *a, **k: ended.append("host"),
    )
    tp = _process(
        tmp_path,
        auto_init=False,
        host_session_info=SimpleNamespace(
            backend="b", session_name="n", subject="s", parent_directory="", extra={}
        ),
        execution_config=_hooks(post=["InterruptedPush", "Push"]),
    )
    with pytest.raises(KeyboardInterrupt), tp:
        raise KeyboardInterrupt  # Ctrl+C during camera warm-up: no stop_task ran
    assert CALLS == ["interrupted push", "push"]
    assert _status(tmp_path) == "stopped"
    assert _session_yaml(tmp_path)["outcome"]["status"] == "stopped"
    assert _session_yaml(tmp_path)["hook_output"]["push"]["end"]["ok"] is True
    assert ended == ["host"]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_failing_step_is_raised_after_the_others_ran(tmp_path, monkeypatch):
    tp = _process(tmp_path, auto_init=False, execution_config=_hooks(post=["Push"]))

    def _broken():
        raise OSError("state file locked")

    monkeypatch.setattr(tp, "_finish_v3_state", _broken)
    with pytest.raises(OSError, match="state file locked"), tp:
        pass
    assert CALLS == ["push"]
    assert _status(tmp_path) == "complete"
    assert _session_yaml(tmp_path)["outcome"]["status"] == "complete"


def test_the_session_ends_once(tmp_path):
    tp = _process(tmp_path, auto_init=False, execution_config=_hooks(post=["Push"]))
    with tp:
        pass
    tp.__exit__(None, None, None)
    assert CALLS == ["push"]


def test_the_teardown_is_guarded_without_a_stop(tmp_path, monkeypatch):
    seen: list = []
    tp = _process(tmp_path, auto_init=False)
    monkeypatch.setattr(
        tp,
        "_record_outcome",
        lambda status: seen.append(signal.getsignal(signal.SIGINT)),
    )
    with tp:
        pass
    assert seen and seen[0] is not signal.default_int_handler
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


class _UntilStopped(TaskRunner):
    def run(self) -> None:
        import time

        while self.continue_task:
            time.sleep(0.01)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_sigterm_ends_the_session_stopped(tmp_path):
    from murineshiftwork.hardware.bpod.sim import SimBpod

    sim = SimBpod()
    sim.open()
    tp = _process(tmp_path, auto_init=False, bpod=sim)
    tp.task_runner = _UntilStopped(bpod=sim)
    interrupts.interrupts_raise()
    with pytest.raises(KeyboardInterrupt), tp:
        tp.run_task()
        signal.raise_signal(signal.SIGTERM)
    tp.task_runner.stop()
    tp.task_runner.join(timeout=5)
    assert _status(tmp_path) == "stopped"
    outcome = _session_yaml(tmp_path)["outcome"]
    assert (outcome["status"], outcome["exit_code"]) == ("stopped", 130)
    assert tpm.operator_stopped()
    assert msw_file(tp.session_paths["session_file_path"], "session.yaml").exists()


def test_a_camera_failing_at_start_ends_the_session_aborted_with_the_end_push(
    tmp_path,
):
    from msw_plugin_api.camera import UNIT_FAILED, UnitResult

    from murineshiftwork.hardware.camera.session import CameraStartError

    failed = [("rce", UnitResult(name="bottom", ok=False, state=UNIT_FAILED))]
    with (
        pytest.raises(CameraStartError),
        _process(tmp_path, auto_init=False, execution_config=_hooks(post=["Push"])),
    ):
        raise CameraStartError("start", failed)  # as CameraSession.start raises it
    data = _session_yaml(tmp_path)
    assert (data["outcome"]["status"], data["outcome"]["exit_code"]) == ("aborted", 1)
    assert data["hook_output"]["push"]["end"]["ok"] is True
    assert _status(tmp_path) == "aborted"
