"""The v2 config writers leave schema 3 files and trees alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from murineshiftwork.logic.config import io
from murineshiftwork.logic.config.models import ValveCalibration

SETUP = """\
schema_version: 3
setups:
  setup-a:
    machine: rig-a
"""


def _tree(tmp_path: Path) -> Path:
    (tmp_path / "machines").mkdir()
    (tmp_path / "setups").mkdir()
    (tmp_path / "subjects").mkdir()
    (tmp_path / "setups" / "setup-a.yaml").write_text(SETUP, encoding="utf-8")
    (tmp_path / "subjects" / "_test_a.yaml").write_text(
        "schema_version: 3\nsubjects: {}\n", encoding="utf-8"
    )
    return tmp_path


def _calibration() -> ValveCalibration:
    return ValveCalibration(
        updated="2026-06-08T10:00:00",
        points=[[0.05, 2.0], [0.1, 5.0], [0.15, 8.0], [0.2, 11.0]],
    )


def test_a_valve_calibration_is_not_written_into_a_schema3_setup(tmp_path) -> None:
    root = _tree(tmp_path)
    with pytest.raises(io.Schema3WriteError, match="schema 3 config file"):
        io.update_valve_calibration(root, "setup-a", 1, _calibration(), force=True)
    assert (root / "setups" / "setup-a.yaml").read_text(encoding="utf-8") == SETUP


def test_stage_positions_are_not_written_into_a_schema3_setup(tmp_path) -> None:
    root = _tree(tmp_path)
    with pytest.raises(io.Schema3WriteError):
        io.update_stage_config(root, "setup-a", {})
    assert (root / "setups" / "setup-a.yaml").read_text(encoding="utf-8") == SETUP


def test_a_file_with_a_minor_version_is_not_written(tmp_path) -> None:
    root = _tree(tmp_path)
    path = root / "setups" / "setup-a.yaml"
    text = SETUP.replace("schema_version: 3", 'schema_version: "3.1"')
    path.write_text(text, encoding="utf-8")
    with pytest.raises(io.Schema3WriteError, match="schema 3 config file"):
        io.update_stage_config(root, "setup-a", {})
    assert path.read_text(encoding="utf-8") == text


def test_subject_state_is_not_written_into_a_schema3_tree(tmp_path) -> None:
    root = _tree(tmp_path)
    with pytest.raises(io.Schema3WriteError):
        io.save_subject_task_state(root, "_test_a", "sequence", {"level": 1})
    with pytest.raises(io.Schema3WriteError, match="schema 3 config tree"):
        io.save_subject_task_state(root, "_test_new", "sequence", {"level": 1})
    assert not (root / "subjects" / "_test_new.yaml").exists()
