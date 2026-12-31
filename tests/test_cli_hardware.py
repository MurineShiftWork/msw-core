"""``msw hardware check`` on a small schema 3 tree with a host file: a pty stands in for
the Bpod, a closed localhost port for a service, nothing real is reached."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from murineshiftwork.cli import run_cli
from murineshiftwork.cli.hardware import hardware_check
from murineshiftwork.cli.parser import parse_args

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="ptys are POSIX")


@pytest.fixture
def pty() -> Iterator[str]:
    master, slave = os.openpty()
    yield os.ttyname(slave)
    os.close(master)
    os.close(slave)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pty: str) -> Path:
    tree = tmp_path / "tree"
    _write(
        tree,
        {
            "machines/bench.yaml": f"""\
                schema_version: 3
                machines:
                  bench:
                    namespace: msw
                    os: linux
                    devices:
                      bpod: {{type: bpod, port: {pty}}}
                      scale: {{type: scale, port: /dev/ttyMSWNOPE}}
                      speaker: {{type: sound, device: card-a}}
                """,
            "setups/rig.yaml": """\
                schema_version: 3
                setups:
                  rig:
                    machine: bench
                    uses: {bpod: bpod}
                  rig-scale:
                    machine: bench
                    uses: {bpod: bpod, scale: scale}
                  rig-sound:
                    machine: bench
                    uses: {bpod: bpod, sound: speaker}
                """,
            "subjects/_test_subject.yaml": """\
                schema_version: 3
                subjects:
                  _test_subject: {}
                """,
        },
    )
    host = tmp_path / "host.yaml"
    host.write_text(
        textwrap.dedent(
            f"""\
            schema_version: 3
            machine: bench
            paths:
              data: {tmp_path / "data"}
              config: {tree}
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    return tree


def test_every_device_and_service_of_the_setup_is_checked(rig, capsys) -> None:
    assert hardware_check("rig") == 0
    out = capsys.readouterr().out
    assert "Hardware check: setup 'rig'" in out
    assert "bpod (bpod)" in out and "data dir" in out
    assert out.rstrip().endswith("2 prechecks: 2 ok")


def test_a_setup_check_without_a_task_checks_the_setups_sound_device(
    rig, capsys, monkeypatch
) -> None:
    import murineshiftwork.logic.sounds as sounds

    asked = []

    def resolve(name, **_):
        asked.append(name)
        return sounds.OutputDevice(2, {"name": "speakers"}, "default")

    monkeypatch.setattr(sounds, "resolve_output_device", resolve)
    assert hardware_check("rig-sound", as_json=True) == 0
    out = json.loads(capsys.readouterr().out)
    (row,) = [c for c in out["prechecks"]["checks"] if c["device"].startswith("sound")]
    assert asked == ["card-a"]
    assert row["result"] == "warn"
    assert (
        row["detail"]
        == "'card-a' not found; the run uses the default output [2] speakers"
    )


def test_a_missing_device_fails_the_check(rig, capsys) -> None:
    assert hardware_check("rig-scale", as_json=True) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["setup"] == "rig-scale" and out["ok"] is False
    rows = {r["device"]: r for r in out["prechecks"]["checks"]}
    assert rows["bpod (bpod)"]["result"] == "ok"
    assert rows["scale (scale)"]["result"] == "fail"
    assert "no such device" in rows["scale (scale)"]["detail"]
    assert rows["data dir"]["result"] == "ok"


def test_a_setup_this_host_cannot_bind_is_a_failed_row(rig, capsys, tmp_path) -> None:
    other = tmp_path / "other.yaml"
    other.write_text(
        f"schema_version: 3\nmachine: elsewhere\npaths:\n  config: {rig}\n",
        encoding="utf-8",
    )
    os.environ["MSW_MACHINE_CONFIG"] = str(other)
    assert hardware_check("rig", as_json=True) == 1
    (row,) = json.loads(capsys.readouterr().out)["prechecks"]["checks"]
    assert (row["device"], row["check"], row["result"]) == ("host", "bind", "fail")
    assert "this host is 'elsewhere'" in row["detail"]


def test_an_unknown_setup_is_a_config_error(rig, capsys) -> None:
    assert hardware_check("nope") == 2
    assert capsys.readouterr().err.strip() == (
        "msw hardware check: no setup 'nope' in the config"
    )


def test_the_cli_reads_the_config_as_a_run_does(rig, tmp_path, capsys) -> None:
    args = parse_args(
        [
            "hardware",
            "check",
            "--setup",
            "rig",
            "-cd",
            str(rig),
            "-f",
            "x.yaml",
            "--host-set",
            "paths.data=/d",
            "--json",
        ]
    )
    assert args["setup_flag"] == "rig" and args["config_dir"] == str(rig)
    assert args["files"] == ["x.yaml"] and args["host_set"] == ["paths.data=/d"]
    assert args["as_json"] is True
    data = tmp_path / "elsewhere"
    with pytest.raises(SystemExit) as info:
        run_cli(
            ["hardware", "check", "rig", "--host-set", f"paths.data={data}", "--json"]
        )
    assert info.value.code == 0
    rows = json.loads(capsys.readouterr().out)["prechecks"]["checks"]
    (data_row,) = [r for r in rows if r["device"] == "data dir"]
    assert data_row["detail"].startswith(str(data))


def test_two_different_setups_are_refused(rig, capsys) -> None:
    with pytest.raises(SystemExit) as info:
        run_cli(["hardware", "check", "rig", "--setup", "rig-scale"])
    assert info.value.code == 2
    assert "two setups given" in capsys.readouterr().err
