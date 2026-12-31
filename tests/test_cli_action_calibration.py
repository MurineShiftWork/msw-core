"""``msw action`` and ``msw calibration`` on a schema 3 tree: the Bpod, valves and
calibrations come from the config, and the Bpod is replaced."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Any

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.host")

from murineshiftwork.cli.action import run_action  # noqa: E402
from murineshiftwork.cli.calibration import run_calibration  # noqa: E402
from murineshiftwork.cli.parser import parse_args  # noqa: E402

CALIBRATION = {
    "substance": "water",
    "measured_at": "2026-05-01T10:00:00+00:00",
    "points": [
        {"open_s": 0.01, "volume_ul": 0.4},
        {"open_s": 0.05, "volume_ul": 2.0},
        {"open_s": 0.1, "volume_ul": 4.0},
    ],
    "fit": {"model": "linear"},
    "provenance": {"source": "migrated"},
}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"schema_version": 3, **data}), encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Machine ``rig`` with a Bpod at a port that exists, box ``box-1`` declaring
    valves 1 and 3 (valve 1 calibrated in ``state/``), setup ``s``."""
    port = tmp_path / "ttyFAKE"
    port.write_text("")
    root = tmp_path / "tree"
    _write(
        root / "machines/rig.yaml",
        {
            "machines": {
                "rig": {
                    "namespace": "msw",
                    "os": "linux",
                    "devices": {
                        "bpod-1": {"type": "bpod", "port": str(port)},
                        "stage-1": {
                            "type": "stage_tower",
                            "port_by_path": "pci-none-usb-0:1:1.0",
                            "axes": {
                                "x": {
                                    "id": 1,
                                    "position_min": 0,
                                    "position_max": 10,
                                    "velocity_max": 0,
                                    "operating_mode": "OP_POSITION",
                                }
                            },
                        },
                    },
                    "boxes": {"box-1": {"valves": {1: {}, 3: {}}}},
                }
            }
        },
    )
    _write(
        root / "state/machines.rig.yaml",
        {
            "machines": {
                "rig": {
                    "boxes": {"box-1": {"valves": {1: {"calibration": CALIBRATION}}}}
                }
            }
        },
    )
    _write(
        root / "setups/s.yaml",
        {
            "setups": {
                "s": {
                    "machine": "rig",
                    "uses": {"bpod": "bpod-1", "box": "box-1", "stage": "stage-1"},
                }
            }
        },
    )
    _write(
        root / "subjects/s001.yaml",
        {"subjects": {"s001": {"identity": {"animal_id": "m0001"}}}},
    )
    host = tmp_path / "host.yaml"
    host.write_text("schema_version: 3\nmachine: rig\n", encoding="utf-8")
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "murineshiftwork.logic.session_lock.LOCK_DIR", tmp_path / "locks"
    )
    return root


class FakeFactory:
    instances: list[FakeFactory] = []

    def __init__(self, serial_port: str = "", **kwargs: Any) -> None:
        self.serial_port = serial_port
        self.opened = False
        FakeFactory.instances.append(self)

    def __enter__(self) -> FakeFactory:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def open(self) -> None:
        self.opened = True


class FakeDriver:
    requests: list[Any] = []

    def __init__(self, bpod: Any) -> None:
        self.bpod = bpod

    def dispatch(self, request: Any) -> None:
        FakeDriver.requests.append(request)


@pytest.fixture(autouse=True)
def bpod(monkeypatch: pytest.MonkeyPatch) -> type[FakeFactory]:
    FakeFactory.instances = []
    FakeDriver.requests = []
    monkeypatch.setattr(
        "murineshiftwork.hardware.bpod.factory.BpodFactory", FakeFactory
    )
    monkeypatch.setattr(
        "murineshiftwork.hardware.bpod.actions.BpodActionDriver", FakeDriver
    )
    return FakeFactory


def _action(tree: Path, *params: str, device: str = "bpod", **kw: Any) -> None:
    run_action(
        setup=kw.pop("setup", "s"),
        device=device,
        action=kw.pop("action", "valve_pulse"),
        params=list(params),
        config_dir=str(tree),
        **kw,
    )


def _refused(capsys: pytest.CaptureFixture, call: Any) -> str:
    with pytest.raises(SystemExit) as info:
        call()
    assert info.value.code == 1
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1
    return err


def test_a_pulse_opens_the_setups_bpod_at_its_port(tree: Path, capsys) -> None:
    _action(tree, "valve_id=1", "duration_s=0.03", "n_pulses=2")
    (factory,) = FakeFactory.instances
    assert factory.serial_port == str(tree.parent / "ttyFAKE") and factory.opened
    (request,) = FakeDriver.requests
    assert request.action == "valve_pulse" and request.device == "bpod-1"
    assert request.params == {
        "valve_id": 1,
        "duration_s": 0.03,
        "n_pulses": 2,
        "inter_pulse_s": 0.15,
    }
    assert "valve 1 of box 'box-1' on bpod-1" in capsys.readouterr().out


def test_a_volume_is_turned_into_an_open_time_by_the_state_calibration(
    tree: Path,
) -> None:
    _action(tree, "valve_id=1", "volume_ul=2", device="bpod-1")
    (request,) = FakeDriver.requests
    assert request.params["duration_s"] == pytest.approx(0.05, abs=1e-3)


def test_simulate_opens_nothing(tree: Path, capsys) -> None:
    _action(tree, "valve_id=3", action="valve_flush", simulate=True)
    out = capsys.readouterr().out
    assert FakeFactory.instances == [] and FakeDriver.requests == []
    assert "200 pulse(s) of 0.0500 s" in out and "valve not calibrated" in out
    assert "simulate: nothing opened" in out


@pytest.mark.parametrize(
    "params, kw, message",
    [
        (
            ["valve_id=6"],
            {},
            "valve_pulse valve [6] is not on box box-1 of rig (valve_id); "
            "the box declares [1, 3]",
        ),
        ([], {}, "give the valve: valve_id=N (box 'box-1' has valves 1, 3)"),
        (
            ["valve_id=3", "volume_ul=2"],
            {},
            "valve 3 of box 'box-1' has no calibration",
        ),
        (["valve_id=1", "volume_ul=2", "duration_s=0.1"], {}, "not both"),
        (["valve_id=1", "port=3"], {}, "unknown parameter 'port'"),
        (["valve_id=x"], {}, "valve_id='x': a number expected"),
        (["valve_id=1"], {"device": "stage"}, "is a stage_tower"),
        (["valve_id=1"], {"device": "scale"}, "setup 's' uses no device 'scale'"),
        (["valve_id=1"], {"action": "valve_open"}, "unknown action 'valve_open'"),
        (["valve_id=1"], {"setup": "other"}, "no setup 'other' in the config"),
    ],
)
def test_a_refused_action_opens_nothing(
    tree: Path, capsys, params: list[str], kw: dict, message: str
) -> None:
    err = _refused(capsys, lambda: _action(tree, *params, simulate=True, **kw))
    assert err.startswith("msw action refused: ") and message in err
    assert FakeFactory.instances == []


def test_a_missing_bpod_link_refuses_only_a_real_action(tree: Path, capsys) -> None:
    (tree.parent / "ttyFAKE").unlink()
    err = _refused(capsys, lambda: _action(tree, "valve_id=1"))
    assert "devices.bpod-1:" in err and "does not exist" in err
    assert FakeFactory.instances == []
    _action(
        tree, "valve_id=1", simulate=True
    )  # the stage's missing link never mattered


def test_a_live_session_on_the_setup_refuses_the_action(tree: Path, capsys) -> None:
    lock = tree.parent / "locks" / "s.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        yaml.safe_dump({"pid": os.getppid(), "host": socket.gethostname()}),
        encoding="utf-8",
    )
    err = _refused(capsys, lambda: _action(tree, "valve_id=1"))
    assert "in use by a running session" in err
    assert FakeFactory.instances == []


def test_the_port_flag_is_refused_with_a_pointer(capsys) -> None:
    with pytest.raises(SystemExit) as info:
        parse_args(["action", "--setup", "s", "-b", "COM3", "bpod", "valve_pulse"])
    assert info.value.code == 2
    assert "-b was removed; ports come from the machine's devices" in (
        capsys.readouterr().err
    )


def test_the_action_takes_the_config_options() -> None:
    args = parse_args(
        ["action", "--setup", "s", "-f", "a.yaml", "--host-set", "paths.x=/y"]
        + ["bpod", "valve_pulse", "valve_id=1", "--simulate"]
    )
    assert args["files"] == ["a.yaml"] and args["host_set"] == ["paths.x=/y"]
    assert args["simulate"] is True and args["params"] == ["valve_id=1"]


def test_plot_reads_the_calibrations_from_state(
    tree: Path, tmp_path: Path, capsys
) -> None:
    run_calibration(setup="s", output_dir=str(tmp_path / "out"), config_dir=str(tree))
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("Saved: ") and "rig.box-1--" in line
    assert Path(line.removeprefix("Saved: ")).stat().st_size > 0


def test_plot_takes_a_machine_or_every_box(tree: Path, tmp_path: Path, capsys) -> None:
    run_calibration(machine="rig", output_dir=str(tmp_path / "a"), config_dir=str(tree))
    run_calibration(output_dir=str(tmp_path / "b"), config_dir=str(tree))
    assert len(list((tmp_path / "a").glob("*.pdf"))) == 1
    assert len(list((tmp_path / "b").glob("*.pdf"))) == 1


def test_plot_never_opens_a_pyplot_figure(
    tree: Path, tmp_path: Path, monkeypatch
) -> None:
    """A pyplot figure starts the GUI backend (Tk on Windows runners)."""
    import matplotlib.pyplot as plt

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("pyplot figure opened")

    monkeypatch.setattr(plt, "figure", refuse)
    monkeypatch.setattr(plt, "subplots", refuse)
    run_calibration(machine="rig", output_dir=str(tmp_path), config_dir=str(tree))
    assert len(list(tmp_path.glob("*.pdf"))) == 1


def test_plot_without_calibrations_says_so(tree: Path, tmp_path: Path, capsys) -> None:
    (tree / "state/machines.rig.yaml").unlink()
    run_calibration(output_dir=str(tmp_path / "out"), config_dir=str(tree))
    assert capsys.readouterr().out.strip() == "no valve calibrations in rig/box-1"


@pytest.mark.parametrize(
    "kw, message",
    [
        ({"setup": "other"}, "no setup 'other' in the config"),
        ({"machine": "other"}, "no machine 'other' in the config"),
        ({"setup": "s", "machine": "rig"}, "give --setup or --machine, not both"),
    ],
)
def test_plot_refusals(tree: Path, capsys, kw: dict, message: str) -> None:
    err = _refused(capsys, lambda: run_calibration(config_dir=str(tree), **kw))
    assert err == f"msw calibration refused: {message}"


def test_the_calibration_parser_takes_the_config_options() -> None:
    args = parse_args(
        ["calibration", "plot", "--machine", "rig", "-f", "state.yaml", "-cd", "t"]
    )
    assert args["machine"] == "rig" and args["files"] == ["state.yaml"]
