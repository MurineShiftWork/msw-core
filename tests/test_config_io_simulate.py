"""v2 config writers in a simulated run, and the reason a calibration was not written."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from murineshiftwork.hardware.simulate_guard import mark_simulated
from murineshiftwork.logic.config import io as config_io
from murineshiftwork.logic.config.models import ValveCalibration


@pytest.fixture
def simulated():
    mark_simulated(True)
    yield
    mark_simulated(False)


def _setup(root: Path) -> Path:
    (root / "setups").mkdir(parents=True)
    path = root / "setups" / "setup-a.yaml"
    path.write_text(yaml.safe_dump({"name": "setup-a"}), encoding="utf-8")
    return path


def test_a_simulated_run_writes_no_task_overrides(tmp_path, simulated, caplog):
    caplog.set_level("INFO")
    config_io.save_subject_task_overrides(tmp_path, "m1", "t", {"stage_position": "p"})
    assert not (tmp_path / "subjects").exists()
    assert "simulate: task_overrides" in caplog.text


def test_a_simulated_run_writes_no_stage_config(tmp_path, simulated, caplog):
    caplog.set_level("INFO")
    path = _setup(tmp_path)
    before = path.read_text(encoding="utf-8")
    assert config_io.update_stage_config(tmp_path, "setup-a", {"axes": {}}) is False
    assert path.read_text(encoding="utf-8") == before
    assert "simulate: stage config of setup 'setup-a' not written" in caplog.text


def test_a_real_run_still_writes_both(tmp_path):
    path = _setup(tmp_path)
    assert config_io.update_stage_config(
        tmp_path, "setup-a", {"known_positions": {"p": {"x": 1}}}
    )
    assert "known_positions" in path.read_text(encoding="utf-8")
    config_io.save_subject_task_overrides(tmp_path, "m1", "t", {"stage_position": "p"})
    assert (tmp_path / "subjects" / "m1.yaml").exists()


def test_the_reason_a_v2_calibration_was_not_written(tmp_path):
    _setup(tmp_path)
    bad = ValveCalibration(updated="2026-12-01T09:00:00", points=[[0.1, 1.0]])
    assert config_io.update_valve_calibration(tmp_path, "setup-a", 1, bad) is False
    reason = config_io.last_calibration_refusal()
    assert reason.startswith("valve 1: ")
    good = ValveCalibration(
        updated="2026-12-01T09:00:00",
        points=[[0.05, 2.0], [0.1, 5.0], [0.15, 8.0], [0.2, 11.0]],
    )
    assert config_io.update_valve_calibration(tmp_path, "setup-a", 1, good) is True
    assert config_io.last_calibration_refusal() == ""
