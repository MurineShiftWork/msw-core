"""``run_outcome``: the exit code and the session YAML's ``outcome`` block."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from murineshiftwork.hardware.camera import session as cam
from murineshiftwork.logic import run_outcome as ro


def _cams(monkeypatch, recorded, lost, video=True, degraded=()):
    monkeypatch.setattr(cam, "run_recorded_cameras", lambda: list(recorded))
    monkeypatch.setattr(cam, "run_lost_cameras", lambda: list(lost))
    monkeypatch.setattr(cam, "run_degraded_cameras", lambda: list(degraded))
    monkeypatch.setattr(cam, "run_requested_video", lambda: video)


CTX = SimpleNamespace(camera_failure="continue", simulate=False, task_settings={})


@pytest.mark.parametrize(
    ("recorded", "lost", "stopped", "code", "result"),
    [
        (["g/a", "g/b"], [], False, 0, "ok"),
        (["g/a"], ["g/b"], False, 4, "partial_cameras"),
        ([], ["g/a", "g/b"], False, 3, "degraded"),
        (["g/a"], ["g/b"], True, 130, "stopped"),
    ],
)
def test_the_outcome_of_a_video_run(monkeypatch, recorded, lost, stopped, code, result):
    _cams(monkeypatch, recorded, lost)
    out = ro.run_outcome(CTX, ["group"], stopped=stopped)
    assert (out["exit_code"], out["result"]) == (code, result)
    assert out["cameras"] == {
        "policy": "continue",
        "recorded": recorded,
        "lost": lost,
        "gaps": [],
    }


def test_a_camera_with_gaps_is_named_apart_not_lost(monkeypatch):
    _cams(monkeypatch, ["g/a", "g/b"], [], degraded=["g/b"])
    out = ro.run_outcome(CTX, ["group"], stopped=False)
    assert (out["exit_code"], out["result"]) == (0, "ok")
    assert (out["cameras"]["lost"], out["cameras"]["gaps"]) == ([], ["g/b"])
    assert "degraded" not in out["cameras"]


def test_a_run_without_video_or_simulated_is_ok(monkeypatch):
    _cams(monkeypatch, [], ["g/a"], video=False)
    assert ro.run_outcome(CTX, ["group"], stopped=False)["result"] == "ok"
    _cams(monkeypatch, [], ["g/a"])
    sim = SimpleNamespace(**{**vars(CTX), "simulate": True})
    assert ro.run_outcome(sim, ["group"], stopped=False)["exit_code"] == 0


def test_the_outcome_is_in_the_session_yaml_before_the_post_hooks(
    monkeypatch, tmp_path
):
    from murineshiftwork.logic import task_process as tpm

    _cams(monkeypatch, ["g/a"], ["g/b"])
    path = tmp_path / "s.msw.session.yaml"
    tp = tpm.TaskProcess.__new__(tpm.TaskProcess)
    tp.session_paths = {"session_file_path": str(tmp_path / "s")}
    tp.input_kwargs = {"run_context": CTX, "camera_groups": ["group"]}
    tp._record_outcome("complete")
    out = yaml.safe_load(path.read_text())["outcome"]
    assert (out["status"], out["exit_code"], out["result"]) == (
        "complete",
        4,
        "partial_cameras",
    )
    tp._record_outcome("aborted")
    out = yaml.safe_load(path.read_text())["outcome"]
    assert (out["exit_code"], out["result"]) == (1, "aborted")
    assert out["cameras"]["lost"] == ["g/b"]


def test_the_hooks_output_is_recorded_after_the_post_hooks(tmp_path):
    from murineshiftwork.logic import task_process as tpm

    tp = tpm.TaskProcess.__new__(tpm.TaskProcess)
    tp.session_paths = {"session_file_path": str(tmp_path / "s")}
    tp._hook_ctx = SimpleNamespace(output={})
    tp._record_hook_output()
    assert not (tmp_path / "s.msw.session.yaml").exists()
    tp._hook_ctx.output["labwatch"] = {"end": {"ok": False, "reason": "HTTP 503"}}
    tp._record_hook_output()
    data = yaml.safe_load((tmp_path / "s.msw.session.yaml").read_text())
    assert data["hook_output"]["labwatch"]["end"]["reason"] == "HTTP 503"
