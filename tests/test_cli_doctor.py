"""``msw doctor`` on a small schema 3 tree and host file: the install and host checks,
then the hardware check of a setup (a pty for the Bpod, closed localhost ports for
services, a fake camera backend)."""

from __future__ import annotations

import json
import os
import socket
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from msw_plugin_api.camera import UNIT_READY, UnitResult

from murineshiftwork.cli import doctor as doctor_mod
from murineshiftwork.cli.doctor import doctor
from murineshiftwork.cli.parser import parse_args

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="ptys are POSIX")


class FakeBackend:
    def __init__(self) -> None:
        self.acq_type, self.version = "video_flir", "1.0"
        self.units: list = []

    def configure(self, settings, units):
        self.units = list(units)

    def preflight(self):
        return [UnitResult(name=u.name, ok=True, state=UNIT_READY) for u in self.units]

    def start(self, target):
        return []

    def stop(self, reason):
        return []

    def close(self):
        pass


class _EntryPoint:
    name, value = "flir_bonsai", "fake:flir_bonsai"

    def load(self):
        return FakeBackend


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


@pytest.fixture
def pty() -> Iterator[str]:
    master, slave = os.openpty()
    yield os.ttyname(slave)
    os.close(master)
    os.close(slave)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pty: str) -> SimpleNamespace:
    tree = tmp_path / "tree"
    _write(
        tree / "machines/bench.yaml",
        f"""\
        schema_version: 3
        machines:
          bench:
            namespace: msw
            os: linux
            devices:
              bpod: {{type: bpod, port: {pty}}}
              cams: {{type: cameras, groups: [{{name: behaviour, backend: flir_bonsai, units: [{{name: top}}]}}]}}
        """,
    )
    _write(
        tree / "setups/rig.yaml",
        """\
        schema_version: 3
        setups:
          rig:
            machine: bench
            uses: {bpod: bpod, cameras: cams}
        """,
    )
    _write(
        tree / "subjects/_test_subject.yaml",
        "schema_version: 3\nsubjects:\n  _test_subject: {}\n",
    )
    host = tmp_path / "host.yaml"
    _write(
        host,
        f"""\
        schema_version: 3
        machine: bench
        paths:
          data: {tmp_path / "data"}
          config: {tree}
        services:
          labwatch:
            url: http://127.0.0.1:{_closed_port()}/
            token: {{secret: lw_token}}
        secrets:
          lw_token: {{env: MSW_TEST_LW_TOKEN}}
        """,
    )
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))
    monkeypatch.setenv("MSW_TEST_LW_TOKEN", "scratch-not-a-token")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    monkeypatch.delenv("BONSAI_EXE", raising=False)
    monkeypatch.setattr(
        "msw_plugin_api.camera.entry_points",
        lambda group: [_EntryPoint()] if group == "msw.camera" else [],
    )
    # the install checks have their own tests: here they look at this environment
    monkeypatch.setattr(
        doctor_mod,
        "check_entry_points",
        lambda: doctor_mod._check("entry points", "ok", ""),
    )
    monkeypatch.setattr(
        doctor_mod,
        "check_task_extras",
        lambda: doctor_mod._check("task extras", "ok", ""),
    )
    return SimpleNamespace(tree=tree, host=host)


def _report(capsys, setup: str = "", **kw):
    code = doctor(setup, as_json=True, **kw)
    data = json.loads(capsys.readouterr().out)
    return code, {c["name"]: c for c in data["checks"]}, data


def test_the_install_host_and_config_without_a_setup(rig, capsys) -> None:
    code, checks, data = _report(capsys)
    assert code == 0 and data["ok"] and data["setup"] is None
    assert checks["host file"]["message"].endswith("machine bench")
    assert (
        "(host paths.config): schema 3.0, 1 machine(s), 1 setup(s)"
        in checks["config"]["message"]
    )
    assert "no alias table" in checks["config"]["message"]
    assert checks["config"]["status"] == "warn"
    assert checks["machine"]["status"] == "ok"
    assert checks["secrets"] == {
        "name": "secrets",
        "status": "ok",
        "message": "lw_token (host-env)",
    }
    assert checks["open ephys"]["status"] == "skip"
    assert not any(name.startswith("hardware") for name in checks)


def test_a_setup_gets_its_hardware_and_cameras_checked(rig, capsys) -> None:
    code, checks, _ = _report(capsys, "rig")
    assert code == 0
    assert checks["hardware: bpod (bpod)"]["message"].startswith("serial open: ok")
    assert checks["hardware: data dir"]["status"] == "ok"
    assert checks["cameras"]["message"] == "1/1 camera(s) ready"


def test_skip_hardware(rig, capsys) -> None:
    code, checks, _ = _report(capsys, "rig", skip_hardware=True)
    assert code == 0
    assert checks["hardware"]["status"] == checks["cameras"]["status"] == "skip"


def test_a_device_that_does_not_open_fails(rig, capsys) -> None:
    machine = rig.tree / "machines/bench.yaml"
    text = machine.read_text().split("port: ")
    machine.write_text(text[0] + "port: /dev/ttyMSWNOPE}\n" + text[1].split("\n", 1)[1])
    code, checks, _ = _report(capsys, "rig")
    assert code == 1
    assert checks["hardware: bpod (bpod)"]["status"] == "fail"


def test_an_unknown_setup_exits_2(rig, capsys) -> None:
    code, checks, _ = _report(capsys, "nope")
    assert code == 2
    assert checks["machine"]["message"] == "no setup 'nope' in the config"
    assert checks["hardware"]["message"] == "setup not found"


def test_a_secret_nothing_defines_fails_and_an_unused_one_warns(
    rig, capsys, monkeypatch
) -> None:
    text = rig.host.read_text().replace("lw_token: {env", "other: {env")
    rig.host.write_text(text)
    code, checks, _ = _report(capsys)
    assert code == 1
    assert checks["secrets"]["status"] == "fail"
    assert "lw_token" in checks["secrets"]["message"]
    monkeypatch.setenv("MSW_SECRET_LW_TOKEN", "scratch-not-a-token")
    _, checks, _ = _report(capsys)
    assert checks["secrets"]["status"] == "warn"
    assert checks["secrets"]["message"].endswith("defined, not referenced: other")


def test_a_host_of_another_machine_fails(rig, capsys) -> None:
    rig.host.write_text(rig.host.read_text().replace("machine: bench", "machine: x"))
    code, checks, _ = _report(capsys, "rig", skip_hardware=True)
    assert code == 1
    assert "this host is 'x'" in checks["machine"]["message"]


def test_a_host_file_that_cannot_be_read_fails(rig, capsys, tmp_path) -> None:
    os.environ["MSW_MACHINE_CONFIG"] = str(tmp_path / "missing.yaml")
    code, checks, _ = _report(capsys, "rig")
    assert code == 2  # no host file: no paths.config, so no config either
    assert checks["host file"]["status"] == checks["config"]["status"] == "fail"
    assert checks["hardware"] == {
        "name": "hardware",
        "status": "skip",
        "message": "no config",
    }


def test_open_ephys_needs_its_package_when_the_machine_declares_it(
    monkeypatch,
) -> None:

    def version(name: str) -> str:
        if name == doctor_mod.OPEN_EPHYS_DIST:
            raise doctor_mod.PackageNotFoundError(name)
        return "1.0"

    monkeypatch.setattr(doctor_mod, "version", version)
    check = doctor_mod.check_open_ephys(SimpleNamespace(services={"openephys": {}}))
    assert (
        check["status"] == "fail"
        and "msw-open-ephys is not installed" in check["message"]
    )
    assert doctor_mod.check_open_ephys(SimpleNamespace(services={}))["status"] == "skip"


def test_task_extras_with_missing_packages_warn(monkeypatch) -> None:
    dist = SimpleNamespace(
        metadata={"Name": "tasks-x"},
        requires=[
            "pyyaml",
            "msw-no-such-package-a; extra == 'qt'",
            "msw-no-such-package-b; extra == 'dev'",
        ],
    )
    dist.metadata = _Metadata({"Name": "tasks-x"}, {"Provides-Extra": ["qt", "dev"]})
    ep = SimpleNamespace(dist=dist)
    monkeypatch.setattr(doctor_mod, "entry_points", lambda group: [ep])
    check = doctor_mod.check_task_extras()
    assert check == {
        "name": "task extras",
        "status": "warn",
        "message": "tasks-x[qt]: msw-no-such-package-a not installed",
    }


class _Metadata(dict):
    def __init__(self, single: dict, multi: dict) -> None:
        super().__init__(single)
        self._multi = multi

    def get_all(self, key: str):
        return self._multi.get(key)


def test_an_entry_point_that_does_not_load_fails(monkeypatch) -> None:
    class Broken:
        group, name = "msw.hooks", "broken"

        def load(self):
            raise ImportError("no module named x")

    class Fine:
        group, name = "msw.hooks", "fine"

        def load(self):
            return object

    monkeypatch.setattr(doctor_mod, "_msw_entry_points", lambda: [Broken(), Fine()])
    check = doctor_mod.check_entry_points()
    assert check["status"] == "fail"
    assert check["message"] == (
        "1/2 do not load: msw.hooks:broken (ImportError: no module named x)"
    )


def test_text_output(rig, capsys) -> None:
    assert doctor() == 0
    out = capsys.readouterr().out
    assert "ok    host file" in out and out.rstrip().endswith(
        "this host: 0 fail, 1 warn"
    )


def test_parser() -> None:
    args = parse_args(
        ["doctor", "--setup", "rig", "-cd", "T", "-f", "x.yaml", "--skip-hardware"]
    )
    assert (args["setup"], args["config_dir"], args["files"]) == (
        "rig",
        "T",
        ["x.yaml"],
    )
    assert args["skip_hardware"] is True and args["func"] is doctor_mod.run_doctor
    assert parse_args(["doctor"])["setup"] == ""


def test_doctor_runs_without_arguments(rig, capsys) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as info:
        run_cli(["doctor"])
    assert info.value.code == 0
    assert capsys.readouterr().out.rstrip().endswith("this host: 0 fail, 1 warn")


def test_the_namespace_in_use_and_where_it_is_named(rig, capsys) -> None:
    _, checks, _ = _report(capsys, "rig", skip_hardware=True)
    assert checks["namespace"]["status"] == "ok"
    assert checks["namespace"]["message"].startswith(
        "msw@4.4 ('msw' from machines.bench.namespace, builtin:msw, sha256 "
    )
    machine = rig.tree / "machines/bench.yaml"
    lines = machine.read_text().splitlines(keepends=True)
    machine.write_text("".join(x for x in lines if "namespace: msw" not in x))
    code, checks, _ = _report(capsys, "rig", skip_hardware=True)
    assert code == 1 and checks["namespace"]["status"] == "fail"
    assert "name no namespace" in checks["namespace"]["message"]
