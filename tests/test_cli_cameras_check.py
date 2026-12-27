"""``msw cameras check`` over fake camera backends found by entry point."""

from __future__ import annotations

import json

import pytest
import yaml
from msw_plugin_api.camera import (
    UNIT_MISSING,
    UNIT_READY,
    CameraConfigError,
    UnitResult,
)

from murineshiftwork.cli import tasks as cli_tasks
from murineshiftwork.cli.cameras import check_cameras
from murineshiftwork.cli.parser import parse_args


class FakeBackend:
    """Reports every camera ready unless named in ``missing``."""

    instances: list[FakeBackend] = []
    missing: set[str] = set()
    interrupt = False

    def __init__(self, acq_type: str) -> None:
        self.acq_type = acq_type
        self.version = "1.2.3"
        self.units: list = []
        self.calls: list[str] = []
        FakeBackend.instances.append(self)

    def configure(self, settings, units):
        self.calls.append("configure")
        if settings.get("bad"):
            raise CameraConfigError("bad settings")
        self.units = list(units)

    def preflight(self):
        self.calls.append("preflight")
        if self.interrupt:
            raise KeyboardInterrupt
        return [
            UnitResult(
                name=u.name,
                ok=u.name not in self.missing,
                state=UNIT_MISSING if u.name in self.missing else UNIT_READY,
                error="not found" if u.name in self.missing else "",
                error_code="not_found" if u.name in self.missing else "",
            )
            for u in self.units
        ]

    def start(self, target):
        self.calls.append("start")
        return []

    def stop(self, reason):
        self.calls.append("stop")
        return []

    def close(self):
        self.calls.append("close")


class _EntryPoint:
    def __init__(self, name, factory):
        self.name, self.value, self._factory = name, f"fake:{name}", factory

    def load(self):
        return self._factory


@pytest.fixture(autouse=True)
def backends(monkeypatch):
    FakeBackend.instances = []
    FakeBackend.missing = set()
    FakeBackend.interrupt = False
    eps = [
        _EntryPoint("flir_bonsai", lambda: FakeBackend("video_flir")),
        _EntryPoint("rce", lambda: FakeBackend("video_rce")),
    ]
    monkeypatch.setattr(
        "msw_plugin_api.camera.entry_points",
        lambda group: eps if group == "msw.camera" else [],
    )
    monkeypatch.delenv("BONSAI_EXE", raising=False)
    return FakeBackend


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """A config dir with setup ``rig``: a video group and an always-on group."""
    (tmp_path / "setups").mkdir()
    (tmp_path / "ensemble.yaml").write_text("agents: []\n")
    monkeypatch.setenv("MSW_DATA_DIR", str(tmp_path / "data"))
    write_setup(
        tmp_path,
        [
            {
                "name": "behaviour",
                "backend": "flir_bonsai",
                "units": [{"name": "top", "hw_id": "12345678"}, {"name": "side"}],
            },
            {
                "name": "pupil",
                "backend": "rce",
                "record": "always",
                "units": [{"name": "eye"}],
                "settings": {"config": "ensemble.yaml"},
            },
        ],
    )
    return tmp_path


def write_setup(config_dir, cameras) -> None:
    (config_dir / "setups" / "rig.yaml").write_text(
        yaml.safe_dump({"name": "rig", "cameras": cameras})
    )


def task_yaml(tmp_path, monkeypatch, settings: dict) -> None:
    path = tmp_path / "bundled" / "task.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(settings))
    monkeypatch.setattr(cli_tasks, "find_task_by_name", lambda task_name: task_name)
    monkeypatch.setattr(cli_tasks, "_task_yaml_path", lambda name: path)


def closed_all():
    return FakeBackend.instances and all(
        b.calls[-1] == "close" and "start" not in b.calls for b in FakeBackend.instances
    )


def test_all_ready_exits_0(config_dir, capsys):
    assert check_cameras("rig", config_dir=str(config_dir)) == 0
    out = capsys.readouterr().out
    assert "behaviour" in out and "12345678" in out and "1.2.3" in out
    assert "3/3 camera(s) ready in 2 group(s)" in out
    assert closed_all()


def test_one_missing_exits_1(config_dir, capsys):
    FakeBackend.missing = {"side"}
    assert check_cameras("rig", config_dir=str(config_dir)) == 1
    out = capsys.readouterr().out
    line = next(
        ln for ln in out.splitlines() if ln.startswith("behaviour") and "side" in ln
    )
    assert "missing" in line and "not_found" in line and "not found" in line
    assert "2/3 camera(s) ready" in out
    assert closed_all()


def test_policy_is_not_applied(config_dir, capsys):
    """A failing camera under camera_failure: raise is reported, not raised."""
    FakeBackend.missing = {"top", "eye"}
    assert check_cameras("rig", config_dir=str(config_dir), as_json=True) == 1
    data = json.loads(capsys.readouterr().out)
    states = {u["name"]: u["state"] for g in data["groups"] for u in g["units"]}
    assert states == {"top": "missing", "side": "ready", "eye": "missing"}


@pytest.mark.parametrize(
    "cameras, message",
    [
        ([{"name": "x", "backend": "nope", "units": [{"name": "a"}]}], "not installed"),
        (
            [{"name": "x", "backend": "rce", "settings": {"config": "gone.yaml"}}],
            "Camera config not found",
        ),
        (
            [
                {
                    "name": "x",
                    "backend": "flir_bonsai",
                    "settings": {"bonsai_exe": "C:/no/Bonsai.exe"},
                }
            ],
            "Bonsai executable not found",
        ),
        (
            [{"name": "x", "backend": "flir_bonsai", "settings": {"bad": True}}],
            "bad settings",
        ),
    ],
)
def test_config_error_exits_2(config_dir, capsys, cameras, message):
    write_setup(config_dir, cameras)
    assert check_cameras("rig", config_dir=str(config_dir)) == 2
    assert message in capsys.readouterr().err
    assert all(b.calls[-1] == "close" for b in FakeBackend.instances)


def test_unknown_setup_exits_2(config_dir, capsys):
    assert check_cameras("other", config_dir=str(config_dir)) == 2
    assert "no setup config" in capsys.readouterr().err


def test_json_shape(config_dir, capsys):
    FakeBackend.missing = {"eye"}
    assert check_cameras("rig", config_dir=str(config_dir), as_json=True) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["setup"] == "rig" and data["task"] is None and data["ok"] is False
    assert [g["name"] for g in data["groups"]] == ["behaviour", "pupil"]
    group = data["groups"][1]
    assert group["backend"] == "rce" and group["backend_version"] == "1.2.3"
    assert group["units"] == [
        {
            "name": "eye",
            "hw_id": "",
            "ok": False,
            "state": "missing",
            "error_code": "not_found",
            "error": "not found",
            "extra": {},
        }
    ]


def test_json_config_error(config_dir, capsys):
    write_setup(config_dir, [{"name": "x", "backend": "nope"}])
    assert check_cameras("rig", config_dir=str(config_dir), as_json=True) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["groups"] == []
    assert "not installed" in data["error"]


def test_backends_closed_after_an_interrupt(config_dir):
    FakeBackend.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        check_cameras("rig", config_dir=str(config_dir))
    assert closed_all()


@pytest.mark.parametrize(
    "settings, groups",
    [
        ({"record_video": False}, ["pupil"]),
        ({"record_video": True}, ["behaviour", "pupil"]),
        ({"record_video": True, "record_cameras": ["top"]}, ["behaviour", "pupil"]),
        ({}, ["behaviour", "pupil"]),
        ({"record_cameras": ["top"]}, ["behaviour", "pupil"]),
    ],
    ids=["off", "on", "on-narrowed", "task-decides", "task-decides-narrowed"],
)
def test_task_decides_the_groups(
    config_dir, tmp_path, monkeypatch, capsys, settings, groups
):
    task_yaml(tmp_path, monkeypatch, settings)
    code = check_cameras("rig", task="t", config_dir=str(config_dir), as_json=True)
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["task"] == "t"
    from_ = "settings" if "record_video" in settings else "task"
    assert data["record_video_from"] == from_
    assert [g["name"] for g in data["groups"]] == groups
    if "record_cameras" in settings:
        assert [u["name"] for u in data["groups"][0]["units"]] == ["top"]


def test_task_with_unknown_record_camera_exits_2(
    config_dir, tmp_path, monkeypatch, capsys
):
    task_yaml(tmp_path, monkeypatch, {"record_video": True, "record_cameras": ["x"]})
    assert check_cameras("rig", task="t", config_dir=str(config_dir)) == 2
    assert "unknown camera" in capsys.readouterr().err


def test_parser_registers_cameras_check():
    args = parse_args(["cameras", "check", "rig", "--task", "seq", "--json"])
    assert (args["setup"], args["task"], args["as_json"]) == ("rig", "seq", True)
    assert args["func"].__name__ == "run_cameras_check"


def test_parser_accepts_setup_as_an_option():
    args = parse_args(["cameras", "check", "--setup", "rig"])
    assert (args["setup"], args["setup_flag"]) == ("", "rig")


@pytest.mark.parametrize(
    ("setup", "flag", "code"),
    [("", "rig", 0), ("rig", "", 0), ("rig", "rig", 0), ("rig", "x", 2), ("", "", 2)],
)
def test_run_cameras_check_takes_either_form(monkeypatch, setup, flag, code):
    from murineshiftwork.cli import cameras

    seen = []
    monkeypatch.setattr(
        cameras, "check_cameras", lambda s, **kw: seen.append(s) or cameras.EXIT_READY
    )
    with pytest.raises(SystemExit) as exc:
        cameras.run_cameras_check(setup=setup, setup_flag=flag)
    assert exc.value.code == code
    assert seen == (["rig"] if code == 0 else [])


# --- schema 3 ---


@pytest.fixture
def v3_tree(tmp_path, monkeypatch):
    """A stand-in V3Config: the setup's groups, and per task a prepared run whose
    settings choose the cameras (as by_task does)."""
    from types import SimpleNamespace

    from murineshiftwork.logic import run_v3
    from murineshiftwork.logic.config.models import CameraGroup, SetupConfig

    (tmp_path / "ensemble.yaml").write_text("agents: []\n")
    monkeypatch.setenv("MSW_DATA_DIR", str(tmp_path / "data"))
    groups = [
        CameraGroup(
            name="behaviour",
            backend="flir_bonsai",
            units=[{"name": "top"}, {"name": "side"}],
        ),
        CameraGroup(
            name="pupil",
            backend="rce",
            record="always",
            units=[{"name": "eye"}],
            settings={"config": "ensemble.yaml"},
        ),
    ]
    asked: list[tuple] = []

    class FakeV3:
        def __init__(self, root, migrate, extra_files=()):
            self.root = tmp_path

        def setup_check(self, setup, **kw):
            asked.append(("groups", kw.get("host_set")))
            return list(groups), bound

        def prepare(self, setup, subject, task, mode=None, **kw):
            asked.append((setup, subject, task))
            asked.append(("prepare", kw.get("host_set")))
            return SimpleNamespace(
                setup=SetupConfig(name=setup, cameras=list(groups)),
                settings={"record_video": True, "record_cameras": ["top"]},
                bound=bound,
            )

    bound = SimpleNamespace(paths={"data": str(tmp_path / "host-data")}, host_set={})

    monkeypatch.setattr(run_v3, "V3Config", FakeV3)
    monkeypatch.delenv("MSW_V3_MIGRATE", raising=False)
    return asked


V3 = {"config_v3": "tree", "v3_migrate": "m", "v3_files": []}


def test_v3_checks_every_camera_of_the_setup(v3_tree, capsys):
    assert check_cameras("rig", v3=V3) == 0
    assert "3/3 camera(s) ready in 2 group(s)" in capsys.readouterr().out
    assert closed_all()


def test_v3_with_a_task_checks_what_its_run_records(v3_tree, capsys):
    code = check_cameras("rig", task="t", v3=V3, subject="s1", as_json=True)
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert [u["name"] for u in data["groups"][0]["units"]] == ["top"]
    assert v3_tree[0] == ("rig", "s1", "t")
    check_cameras("rig", task="t", v3=V3, as_json=True)
    assert v3_tree[-2] == ("rig", "_test_subject", "t")


def test_v3_takes_the_data_dir_as_a_run_does(v3_tree, monkeypatch, tmp_path):
    from murineshiftwork.cli import evaluate

    seen: list[str] = []
    real = evaluate._resolve_camera_groups

    def spy(args, setup_config):
        seen.append(args["out_path"])
        return real(args, setup_config)

    monkeypatch.setattr(evaluate, "_resolve_camera_groups", spy)
    check_cameras("rig", v3=V3, as_json=True)
    check_cameras("rig", task="t", v3=V3, as_json=True)
    check_cameras("rig", v3={**V3, "out_path": str(tmp_path / "o")}, as_json=True)
    assert seen == [
        str(tmp_path / "host-data"),
        str(tmp_path / "host-data"),
        str((tmp_path / "o").resolve()),
    ]


def test_v3_passes_host_values_to_the_bind(v3_tree, capsys):
    v3 = {**V3, "host_set": ["paths.data=/d"]}
    check_cameras("rig", v3=v3, as_json=True)
    check_cameras("rig", task="t", v3=v3, as_json=True)
    assert ("groups", ["paths.data=/d"]) in v3_tree
    assert ("prepare", ["paths.data=/d"]) in v3_tree


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"v3": {**V3, "v3_migrate": None}}, "--v3-migrate is required"),
        ({"v3": V3, "config_dir": "v2"}, "-cd not taken with --v3"),
        ({"subject": "s1"}, "-s is taken with --v3 only"),
        (
            {"v3": {"config_v3": None, "host_set": ["paths.data=/d"]}},
            "--host-set is taken with --v3 only",
        ),
    ],
    ids=["no-migrate", "with-cd", "subject-without-v3", "host-set-without-v3"],
)
def test_v3_option_errors_exit_2(v3_tree, capsys, kw, message):
    assert check_cameras("rig", as_json=True, **kw) == 2
    assert message in json.loads(capsys.readouterr().out)["error"]


def test_the_cli_takes_the_v3_options():
    args = parse_args(
        [
            "cameras",
            "check",
            "rig",
            "-t",
            "seq",
            "-s",
            "m1",
            "--v3",
            "t",
            "--v3-migrate",
            "m",
        ]
    )
    assert (args["subject"], args["config_v3"], args["v3_migrate"]) == ("m1", "t", "m")


def test_v3_task_without_record_video_checks_the_video_groups(
    v3_tree, monkeypatch, capsys
):
    """Video tasks pass record_video=True in their code, not their settings."""
    from types import SimpleNamespace

    from murineshiftwork.logic import run_v3

    real = run_v3.V3Config.prepare

    def prepare(self, *a, **kw):
        out = real(self, *a, **kw)
        return SimpleNamespace(setup=out.setup, settings={}, bound=out.bound)

    monkeypatch.setattr(run_v3.V3Config, "prepare", prepare)
    assert check_cameras("rig", task="t", v3=V3) == 0
    out = capsys.readouterr().out
    assert "3/3 camera(s) ready in 2 group(s)" in out
    assert "the task decides" in out
