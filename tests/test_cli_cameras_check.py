"""``msw cameras check`` over fake camera backends found by entry point, with a
stand-in schema 3 config."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from msw_plugin_api.camera import (
    UNIT_MISSING,
    UNIT_READY,
    CameraConfigError,
    UnitResult,
)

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


BEHAVIOUR = {
    "name": "behaviour",
    "backend": "flir_bonsai",
    "units": [{"name": "top", "hw_id": "12345678"}, {"name": "side"}],
}
PUPIL = {
    "name": "pupil",
    "backend": "rce",
    "record": "always",
    "units": [{"name": "eye"}],
    "settings": {"config": "ensemble.yaml"},
}


@pytest.fixture
def config(tmp_path, monkeypatch):
    """A stand-in schema 3 config with setup ``rig``: a video group and an always-on
    group; ``config.settings`` are the task settings of a prepared run, and
    ``config.asked`` records what the command asked for."""
    from murineshiftwork.logic import config_source, run_v3
    from murineshiftwork.logic.config.models import CameraGroup, SetupConfig

    (tmp_path / "ensemble.yaml").write_text("agents: []\n")
    state = SimpleNamespace(groups=[BEHAVIOUR, PUPIL], settings={}, asked=[])
    bound = SimpleNamespace(paths={"data": str(tmp_path / "host-data")}, host_set={})

    def groups():
        return [CameraGroup(**g) for g in state.groups]

    class FakeV3:
        root = tmp_path

        @classmethod
        def from_source(cls, source):
            state.asked.append(("source", source))
            return cls()

        def setup_check(self, setup, **kw):
            if setup != "rig":
                raise run_v3.RunV3Error(f"no setup {setup!r} in the config")
            state.asked.append(("groups", kw.get("host_set")))
            return groups(), bound

        def prepare(self, setup, subject, task, mode=None, **kw):
            state.asked.append((setup, subject, task))
            state.asked.append(("prepare", kw.get("host_set")))
            state.secrets_for = kw.get("secrets_for")
            return SimpleNamespace(
                setup=SetupConfig(name=setup, cameras=groups()),
                settings=dict(state.settings),
                bound=bound,
            )

    def source(config_dir="", files=(), **kw):
        return SimpleNamespace(config_dir=config_dir, files=list(files), **kw)

    monkeypatch.setattr(run_v3, "V3Config", FakeV3)
    monkeypatch.setattr(config_source, "config_source", source)
    monkeypatch.setattr(
        "murineshiftwork.cli.tasks.find_task_by_name", lambda task_name: task_name
    )
    return state


def closed_all():
    return FakeBackend.instances and all(
        b.calls[-1] == "close" and "start" not in b.calls for b in FakeBackend.instances
    )


def test_all_ready_exits_0(config, capsys):
    assert check_cameras("rig") == 0
    out = capsys.readouterr().out
    assert "behaviour" in out and "12345678" in out and "1.2.3" in out
    assert "3/3 camera(s) ready in 2 group(s)" in out
    assert closed_all()


def test_one_missing_exits_1(config, capsys):
    FakeBackend.missing = {"side"}
    assert check_cameras("rig") == 1
    out = capsys.readouterr().out
    line = next(
        ln for ln in out.splitlines() if ln.startswith("behaviour") and "side" in ln
    )
    assert "missing" in line and "not_found" in line and "not found" in line
    assert "2/3 camera(s) ready" in out
    assert closed_all()


def test_policy_is_not_applied(config, capsys):
    """A failing camera under camera failure raise is reported, not raised."""
    FakeBackend.missing = {"top", "eye"}
    assert check_cameras("rig", as_json=True) == 1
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
def test_config_error_exits_2(config, capsys, cameras, message):
    config.groups = cameras
    assert check_cameras("rig") == 2
    assert message in capsys.readouterr().err
    assert all(b.calls[-1] == "close" for b in FakeBackend.instances)


def test_unknown_setup_exits_2(config, capsys):
    assert check_cameras("other") == 2
    assert "no setup 'other' in the config" in capsys.readouterr().err


def test_json_shape(config, capsys):
    FakeBackend.missing = {"eye"}
    assert check_cameras("rig", as_json=True) == 1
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


def test_json_config_error(config, capsys):
    config.groups = [{"name": "x", "backend": "nope"}]
    assert check_cameras("rig", as_json=True) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["groups"] == []
    assert "not installed" in data["error"]


def test_backends_closed_after_an_interrupt(config):
    FakeBackend.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        check_cameras("rig")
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
def test_task_decides_the_groups(config, capsys, settings, groups):
    config.settings = settings
    assert check_cameras("rig", task="t", as_json=True) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["task"] == "t"
    from_ = "settings" if "record_video" in settings else "task"
    assert data["record_video_from"] == from_
    assert [g["name"] for g in data["groups"]] == groups
    if "record_cameras" in settings:
        assert [u["name"] for u in data["groups"][0]["units"]] == ["top"]


def test_task_with_unknown_record_camera_exits_2(config, capsys):
    config.settings = {"record_video": True, "record_cameras": ["x"]}
    assert check_cameras("rig", task="t") == 2
    assert "unknown camera" in capsys.readouterr().err


def test_a_task_checks_the_run_of_its_subject(config, capsys):
    assert check_cameras("rig", task="t", subject="s1", as_json=True) == 0
    assert ("rig", "s1", "t") in config.asked
    check_cameras("rig", task="t", as_json=True)
    assert config.asked[-2] == ("rig", "_test_subject", "t")


def test_the_data_dir_is_picked_as_a_run_does(config, monkeypatch, tmp_path):
    from murineshiftwork.cli import evaluate

    seen: list[str] = []
    real = evaluate._resolve_camera_groups

    def spy(args, setup_config):
        seen.append(args["out_path"])
        return real(args, setup_config)

    monkeypatch.setattr(evaluate, "_resolve_camera_groups", spy)
    check_cameras("rig", as_json=True)
    check_cameras("rig", task="t", as_json=True)
    check_cameras("rig", config={"out_path": str(tmp_path / "o")}, as_json=True)
    assert seen == [
        str(tmp_path / "host-data"),
        str(tmp_path / "host-data"),
        str((tmp_path / "o").resolve()),
    ]


def test_the_config_and_host_values_reach_the_config(config, capsys):
    given = {"config_dir": "tree", "files": ["a.yaml"], "host_set": ["paths.data=/d"]}
    check_cameras("rig", config=given, as_json=True)
    check_cameras("rig", task="t", config=given, as_json=True)
    assert ("groups", ["paths.data=/d"]) in config.asked
    assert ("prepare", ["paths.data=/d"]) in config.asked
    sources = [a[1] for a in config.asked if a[0] == "source"]
    assert (sources[0].config_dir, sources[0].files) == ("tree", ["a.yaml"])
    # the alias table is needed to translate a task's settings only
    assert [s.need_aliases for s in sources] == [False, True]


def test_parser_registers_cameras_check():
    args = parse_args(["cameras", "check", "rig", "--task", "seq", "--json"])
    assert (args["setup"], args["task"], args["as_json"]) == ("rig", "seq", True)
    assert args["func"].__name__ == "run_cameras_check"


def test_parser_accepts_setup_as_an_option():
    args = parse_args(["cameras", "check", "--setup", "rig"])
    assert (args["setup"], args["setup_flag"]) == ("", "rig")


def test_the_cli_takes_the_config_options():
    args = parse_args(
        ["cameras", "check", "rig", "-t", "seq", "-s", "m1", "-cd", "t", "-f", "a.yaml"]
    )
    assert (args["subject"], args["config_dir"], args["files"]) == (
        "m1",
        "t",
        ["a.yaml"],
    )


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


def test_no_config_exits_2(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    assert check_cameras("rig", as_json=True) == 2
    assert "no config" in json.loads(capsys.readouterr().out)["error"]
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "no-host.yaml"))
    assert check_cameras("rig", as_json=True) == 2
    assert "MSW_MACHINE_CONFIG" in json.loads(capsys.readouterr().out)["error"]


def test_a_dry_run_lists_what_would_be_checked_and_contacts_nothing(config, capsys):
    agents = {"agent-a": {"url": "http://agent-a.example.invalid/api/v1"}}
    config.groups = [
        BEHAVIOUR,
        {**PUPIL, "settings": {**PUPIL["settings"], "agents": agents}},
    ]
    assert check_cameras("rig", dry_run=True) == 0
    out = capsys.readouterr().out
    assert FakeBackend.instances == []  # no backend loaded, configured or asked
    assert "12345678" in out and "http://agent-a.example.invalid/api/v1" in out
    assert "no camera agent token in the host file" in out
    assert "dry run: 2 group(s) would be checked; nothing contacted" in out


def test_a_dry_run_in_json_names_the_secrets_not_their_values(config, capsys):
    config.groups = [{**PUPIL, "settings": {**PUPIL["settings"], "token": "tok-1"}}]
    assert check_cameras("rig", as_json=True, dry_run=True) == 0
    text = capsys.readouterr().out
    data = json.loads(text)
    assert data["dry_run"] is True and data["ok"] is True
    assert data["groups"][0]["units"] == [{"name": "eye", "hw_id": ""}]
    assert data["groups"][0]["config"].endswith("ensemble.yaml")
    assert "tok-1" not in text
    assert FakeBackend.instances == []


def test_a_dry_run_reports_a_config_error(config, capsys):
    assert check_cameras("other", dry_run=True) == 2
    assert "no setup 'other' in the config" in capsys.readouterr().err


def test_a_task_check_binds_the_camera_secrets_only(config, capsys):
    check_cameras("rig", task="sequence")
    assert config.secrets_for == ("cameras",)


def test_the_parser_takes_dry_run():
    args = parse_args(["cameras", "check", "rig", "--dry-run"])
    assert args["dry_run"] is True
