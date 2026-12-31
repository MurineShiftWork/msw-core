"""A schema 3 run's state changes: recorded during the run, applied at its end."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

pytest.importorskip("murineshiftwork.output")

from murineshiftwork.config import RunRequest  # noqa: E402
from murineshiftwork.config.frozen import thaw  # noqa: E402
from murineshiftwork.config.layered import load_layered  # noqa: E402
from murineshiftwork.config.layered_resolve import resolve_layered  # noqa: E402

from murineshiftwork.logic.config import io as config_io  # noqa: E402
from murineshiftwork.logic.config.models import ValveCalibration  # noqa: E402
from murineshiftwork.logic.state_v3 import StateRecorder, active_recorder  # noqa: E402

SUBJECT = "s001"
POINTS = [[0.01, 0.5], [0.05, 2.0], [0.1, 4.5]]


def _tree(root: Path) -> Path:
    calibration = {
        "substance": "water",
        "measured_at": "2026-05-01T10:00:00+00:00",
        "points": [{"open_s": s, "volume_ul": ul} for s, ul in POINTS],
        "provenance": {"source": "migrated"},
    }
    files: dict[str, dict[str, Any]] = {
        "machines/rig.yaml": {
            "machines": {
                "rig": {
                    "namespace": "msw",
                    "os": "linux",
                    "devices": {"bpod": {"type": "bpod", "port": "ttyACM0"}},
                    "boxes": {
                        "box": {
                            "ports": {
                                1: {
                                    "reward": {
                                        "modality": "liquid",
                                        "substance": "water",
                                    }
                                },
                                2: {
                                    "reward": {
                                        "modality": "liquid",
                                        "substance": "sucrose",
                                    }
                                },
                            },
                            "valves": {
                                1: {"calibration": calibration},
                                2: {"calibration": calibration},
                            },
                        }
                    },
                }
            }
        },
        "setups/s.yaml": {
            "setups": {"s": {"machine": "rig", "uses": {"bpod": "bpod", "box": "box"}}}
        },
        "subjects/s.yaml": {
            "subjects": {SUBJECT: {"identity": {"animal_id": "m0001"}}}
        },
        "state/s.yaml": {
            "subjects": {
                SUBJECT: {"state": {"tasks": {"t": {"curriculum": {"level": 3}}}}}
            }
        },
    }
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump({"schema_version": 3, **data}, sort_keys=False),
            encoding="utf-8",
        )
    return root


def load_config(root: Path, extra_files: tuple[Path, ...] = ()) -> Any:
    return load_layered(root, extra_files)


def _prepared(
    root: Path | None,
    *,
    extra_files: tuple[Path, ...] = (),
    simulated: bool = False,
    state_write: str = "tree",
) -> SimpleNamespace:
    """What the recorder reads of a prepared run (the seam the runner fills)."""
    loaded = load_layered(root, extra_files)
    run = resolve_layered(
        loaded,
        RunRequest.session("s", SUBJECT, "t"),
        package_defaults={},
        known_tasks=["t"],
    ).run
    return SimpleNamespace(
        run=run,
        bound=SimpleNamespace(boxes=thaw(run.boxes), simulated=simulated),
        config_root=str(root) if state_write == "tree" else "",
        state_write=state_write,
        document=loaded.document,
    )


@pytest.fixture(params=[False])
def recorder(tmp_path: Path, request):
    root = _tree(tmp_path / "tree")
    prepared = _prepared(root, simulated=request.param)
    session = tmp_path / "session"
    session.mkdir()
    rec = StateRecorder(prepared)
    rec.activate()
    rec.attach(str(session), "base")
    yield rec
    rec.finish()


def _lines(rec: StateRecorder) -> list[dict[str, Any]]:
    text = rec.connector.path("state").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_v2_state_calls_are_recorded_then_applied_to_the_tree(recorder, tmp_path):
    loaded = config_io.load_subject_config("ignored", SUBJECT)
    assert loaded.task_state == {"t": {"curriculum": {"level": 3}}}

    config_io.save_subject_task_state(
        "ignored", SUBJECT, "t", {"curriculum": {"level": 4}}
    )
    config_io.save_subject_task_state(
        "ignored", SUBJECT, "t", {"curriculum": {"level": 5}}
    )
    # the run sees its own saves; nothing is in the tree yet
    assert config_io.load_subject_config("x", SUBJECT).task_state["t"] == {
        "curriculum": {"level": 5}
    }
    tree = Path(recorder.connector.config_root)
    assert "level: 3" in (tree / "state" / "s.yaml").read_text()
    lines = _lines(recorder)
    assert [(u["path"], u["op"], u["before"]) for u in lines] == [
        ("/state/tasks/t/curriculum", "merge", {"level": 3}),
    ] * 2

    record = recorder.finish()
    assert len(record["applied"]) == 2 and not record["conflicts"]
    state = load_config(tree).document.subjects[SUBJECT].state
    assert state.tasks["t"] == {"curriculum": {"level": 5}}
    assert state.updated.run_id == recorder.run_id
    # one state file per subject: written where the subject's state was read
    assert "level: 5" in (tree / "state" / "s.yaml").read_text()
    assert not (tree / "state" / f"{SUBJECT}.yaml").exists()
    assert active_recorder() is None
    assert recorder.finish() == {}  # once


def test_a_calibration_becomes_the_valves_schema_3_record(recorder):
    cal = ValveCalibration(updated="2026-12-01T09:00:00", points=POINTS)
    assert config_io.update_valve_calibration("ignored", "s", 2, cal) is True
    assert config_io.last_calibration_refusal() == ""
    [line] = _lines(recorder)
    assert line["target"] == {"kind": "box", "name": "box", "id": "rig"}
    assert line["path"] == "/valves/2/calibration"
    value = line["value"]
    assert value["substance"] == "sucrose"  # the port's reward
    assert value["provenance"] == {"source": "procedure", "run_id": recorder.run_id}
    assert value["fit"]["points_sha256"] and value["fit"]["coefficients"]
    assert value["measured_at"].startswith("2026-12-01T09:00:00")
    assert value["measured_at"] != "2026-12-01T09:00:00"  # has its zone

    recorder.finish()
    tree = Path(recorder.connector.config_root)
    box = load_config(tree).document.machines["rig"].boxes["box"]
    assert box.valves[2].calibration.provenance.run_id == recorder.run_id
    assert box.valves[1].calibration.provenance.source == "migrated"
    assert (tree / "state" / "machines.rig.yaml").is_file()


def test_a_failed_quality_check_records_nothing_unless_forced(recorder, monkeypatch):
    cal = ValveCalibration(updated="2026-12-01T09:00:00", points=POINTS)
    monkeypatch.setattr(ValveCalibration, "check_quality", lambda self: (False, "bad"))
    assert config_io.update_valve_calibration("x", "s", 1, cal) is False
    assert not recorder.connector.path("state").exists()
    assert config_io.update_valve_calibration("x", "s", 1, cal, force=True) is True


def test_a_task_names_the_subject_by_its_folder_name(recorder):
    # tasks receive the folder name as ``subject``; state is recorded under the key
    folder = f"{SUBJECT}_m0001"
    assert config_io.load_subject_config("x", folder).task_state == {
        "t": {"curriculum": {"level": 3}}
    }
    config_io.save_subject_task_state("x", folder, "t", {"curriculum": {"level": 4}})
    (line,) = _lines(recorder)
    assert line["target"]["name"] == SUBJECT
    record = recorder.finish()
    assert len(record["applied"]) == 1


@pytest.mark.parametrize(
    ("call", "match"),
    [
        (
            lambda: config_io.update_valve_calibration("x", "other", 1, _cal()),
            "setup 'other'",
        ),
        (lambda: config_io.update_valve_calibration("x", "s", 9, _cal()), "no valve 9"),
        (
            lambda: config_io.save_subject_task_state("x", "s999_m9", "t", {"a": 1}),
            "state for s999_m9/t",
        ),
    ],
    ids=["other-setup", "unknown-valve", "other-subject"],
)
def test_writes_outside_the_run_are_refused(recorder, call, match):
    with pytest.raises(ValueError, match=match):
        call()


def _cal() -> ValveCalibration:
    return ValveCalibration(updated="2026-12-01T09:00:00", points=POINTS)


def test_without_a_schema_3_run_the_v2_writers_are_unchanged(tmp_path):
    assert active_recorder() is None
    (tmp_path / "subjects").mkdir()
    config_io.save_subject_task_state(tmp_path, "s1", "t", {"level": 2})
    assert config_io.load_subject_config(tmp_path, "s1").task_state == {
        "t": {"level": 2}
    }


def test_state_is_applied_before_the_post_task_hooks(monkeypatch, tmp_path):
    from murineshiftwork.hardware.camera import session as camera_session
    from murineshiftwork.logic import task_process as tp_mod

    order: list[str] = []
    written: dict = {}
    monkeypatch.setattr(camera_session, "stop_run_sessions", lambda reason: None)
    monkeypatch.setattr(
        tp_mod, "run_post_hooks", lambda hooks, ctx: order.append("hooks")
    )
    monkeypatch.setattr(tp_mod, "finalize_acquisition_in_session", lambda *a, **k: None)
    monkeypatch.setattr(
        tp_mod, "update_session_yaml", lambda path, **sections: written.update(sections)
    )
    tp = tp_mod.TaskProcess.__new__(tp_mod.TaskProcess)
    tp._hook_ctx, tp._post_hooks = object(), []
    tp.task_runner, tp.input_kwargs = None, {}
    tp.session_paths = {
        "session_folder": str(tmp_path / "c" / "a"),
        "session_basename": "a",
        "session_file_path": str(tmp_path / "a"),
    }
    tp._stop_requested = False
    tp.exit_safely = lambda: order.append("exit")
    tp._end_status = lambda *a: "complete"

    class Recorder:
        def finish(self):
            order.append("state")
            return {"applied": ["u"]}

    tp._v3_state = Recorder()
    tp.__exit__(None, None, None)
    assert order == ["state", "hooks", "exit"]
    assert written["state_apply"] == {"applied": ["u"]}
    assert written["outcome"]["status"] == "complete"  # also before the hooks


def test_an_update_before_the_session_exists_is_written_on_attach(tmp_path):
    root = _tree(tmp_path / "tree")
    rec = StateRecorder(_prepared(root))
    rec.activate()
    try:
        assert config_io.load_subject_config("x", SUBJECT).task_state["t"]["curriculum"]
        config_io.save_subject_task_state(
            "x", SUBJECT, "t", {"curriculum": {"level": 9}}
        )
        (tmp_path / "s").mkdir()
        rec.attach(str(tmp_path / "s"), "b")
        assert len(_lines(rec)) == 1
    finally:
        assert len(rec.finish()["applied"]) == 1


def test_a_forced_calibration_without_points_is_not_recorded(recorder, monkeypatch):
    cal = ValveCalibration(updated="2026-12-01T09:00:00", points=[])
    monkeypatch.setattr(ValveCalibration, "check_quality", lambda self: (False, "none"))
    assert config_io.update_valve_calibration("x", "s", 1, cal, force=True) is False
    assert not recorder.connector.path("state").exists()


@pytest.mark.parametrize("recorder", [True], indirect=True)
def test_a_simulated_run_records_but_does_not_apply(recorder):
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 7}})
    assert len(_lines(recorder)) == 1
    record = recorder.finish()
    assert not record["applied"]
    assert {n["reason"] for n in record["not_applied"]} == {"simulated run"}
    tree = Path(recorder.connector.config_root)
    assert "level: 3" in (tree / "state" / "s.yaml").read_text()


def test_the_loaded_state_is_plain_and_mutable(recorder):
    state = recorder.task_state("t")
    assert type(state) is dict and type(state["curriculum"]) is dict
    state["curriculum"]["level"] = 99  # a task may change what it loaded
    assert recorder.task_state("t")["curriculum"]["level"] == 3
    loaded = config_io.load_subject_config("x", SUBJECT).task_state["t"]
    loaded["curriculum"]["level"] = 4


def test_a_negative_volume_is_refused_with_the_reason(recorder, caplog):
    cal = ValveCalibration(
        updated="2026-12-01T09:00:00", points=[[0.01, -0.02], *POINTS[1:]]
    )
    reason = "valve 1: volume at 0.01 s is -0.02 ul; schema 3 needs >= 0"
    assert recorder._calibration_record("1", cal) == (None, reason)
    assert config_io.update_valve_calibration("x", "s", 1, cal, force=True) is False
    assert recorder.last_refusal == reason
    assert config_io.last_calibration_refusal() == reason
    assert reason in caplog.text
    assert not recorder.connector.path("state").exists()


def test_a_failed_apply_is_recorded_in_the_session_yaml(
    recorder, monkeypatch, tmp_path
):
    from murineshiftwork.logic import task_process as tp_mod

    written: dict = {}
    monkeypatch.setattr(
        tp_mod, "update_session_yaml", lambda path, **sections: written.update(sections)
    )
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 4}})
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 5}})

    def _broken(*a, **k):
        raise RuntimeError("config tree does not load\nsecond line")

    monkeypatch.setattr(recorder.connector, "apply_state", _broken)
    tp = tp_mod.TaskProcess.__new__(tp_mod.TaskProcess)
    tp._v3_state = recorder
    tp.session_paths = {"session_file_path": str(tmp_path / "a")}
    tp._finish_v3_state()
    assert written["state_apply"] == {
        "error": "RuntimeError: config tree does not load",
        "pending": 2,
        "file": "base.msw.state.jsonl",
    }


def _state_text(root: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted((root / "state").glob("*.yaml"))}


def test_a_returned_run_writes_nothing_and_returns_the_state(tmp_path):
    root = _tree(tmp_path / "tree")
    before = _state_text(root)
    rec = StateRecorder(_prepared(root, state_write="return"))
    rec.activate()
    (tmp_path / "s").mkdir()
    rec.attach(str(tmp_path / "s"), "b")
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 6}})
    assert config_io.update_valve_calibration("x", "s", 2, _cal()) is True
    record = rec.finish()
    assert len(record["applied"]) == 2 and not record["conflicts"]
    assert _state_text(root) == before  # nothing on disk
    returned = rec.returned
    assert returned is not None and returned["subject"] == SUBJECT
    doc = returned["document"]
    assert doc["subjects"][SUBJECT]["state"]["tasks"]["t"] == {
        "curriculum": {"level": 6}
    }
    valve = doc["machines"]["rig"]["boxes"]["box"]["valves"]["2"]["calibration"]
    assert valve["provenance"]["run_id"] == rec.run_id
    assert returned["basis"] == rec.basis != returned["revision"]

    # the requester submits it with the next run: it is that run's state
    submitted = tmp_path / "returned.yaml"
    submitted.write_text(yaml.safe_dump(doc), encoding="utf-8")
    again = _prepared(root, extra_files=(submitted,), state_write="return")
    assert again.run.state_revision == returned["revision"]
    assert again.run.state == {"curriculum": {"level": 6}}


def test_a_simulated_returned_run_returns_the_state_it_started_from(tmp_path):
    root = _tree(tmp_path / "tree")
    rec = StateRecorder(_prepared(root, simulated=True, state_write="return"))
    rec.activate()
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 6}})
    record = rec.finish()
    assert {n["reason"] for n in record["not_applied"]} == {"simulated run"}
    assert rec.returned["revision"] == rec.basis


def test_a_run_on_state_from_a_file_older_than_the_tree_gives_conflicts(tmp_path):
    root = _tree(tmp_path / "tree")
    older = tmp_path / "older.yaml"
    older.write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "subjects": {
                    SUBJECT: {"state": {"tasks": {"t": {"curriculum": {"level": 1}}}}}
                },
            }
        ),
        encoding="utf-8",
    )
    rec = StateRecorder(_prepared(root, extra_files=(older,)))
    rec.activate()
    (tmp_path / "s").mkdir()
    rec.attach(str(tmp_path / "s"), "b")
    assert config_io.load_subject_config("x", SUBJECT).task_state["t"] == {
        "curriculum": {"level": 1}
    }
    config_io.save_subject_task_state("x", SUBJECT, "t", {"curriculum": {"level": 2}})
    record = rec.finish()
    # the tree's state is not the file's: recorded as a conflict, never silent
    [conflict] = record["conflicts"]
    assert conflict["path"] == "/state/tasks/t/curriculum"
    assert "level: 2" in (root / "state" / "s.yaml").read_text()
