"""Running a schema 3 config: hooks by name, the v2 setup, the CLI guards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("murineshiftwork.config.resolve")

from murineshiftwork.cli.evaluate import check_v3_args  # noqa: E402
from murineshiftwork.cli.parser import parse_args  # noqa: E402
from murineshiftwork.hooks.base import TaskHook  # noqa: E402
from murineshiftwork.hooks.context import HookContext  # noqa: E402
from murineshiftwork.logic import run_v3  # noqa: E402
from murineshiftwork.logic.migrate.aliases import AliasTable  # noqa: E402


class _Hook(TaskHook):
    pass


class _EntryPoint(SimpleNamespace):
    def load(self) -> type:
        return self.cls


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> None:
    eps = [_EntryPoint(name="push", cls=_Hook)]
    monkeypatch.setattr(run_v3, "entry_points", lambda group: eps)


PATH = f"{_Hook.__module__}.{_Hook.__qualname__}"


def test_a_hook_is_found_by_name_with_its_settings(registered: None) -> None:
    hooks = run_v3._hooks({"push": {"phase": "post_task", "timeout_s": 5}})
    assert hooks == {
        "push": {"phases": ("post_task",), "path": PATH, "settings": {"timeout_s": 5}}
    }


def test_a_hook_can_run_at_the_start_and_the_end(registered: None) -> None:
    hooks = run_v3._hooks({"push": {"phase": ["pre_task", "post_task"]}})
    assert hooks["push"]["phases"] == ("pre_task", "post_task")


def test_a_disabled_hook_is_left_out(registered: None) -> None:
    assert run_v3._hooks({"push": {"phase": "post_task", "enabled": False}}) == {}


def test_an_unregistered_hook_refuses_the_run(registered: None) -> None:
    with pytest.raises(
        run_v3.RunV3Error, match=r"settings\.hooks\.other: no installed"
    ):
        run_v3._hooks({"other": {"phase": "pre_task"}})


def test_an_unknown_phase_refuses_the_run(registered: None) -> None:
    with pytest.raises(run_v3.RunV3Error, match="phase 'during'"):
        run_v3._hooks({"push": {"phase": "during"}})
    with pytest.raises(run_v3.RunV3Error, match="phase"):
        run_v3._hooks({"push": {"phase": ["pre_task", "during"]}})


def test_the_hook_context_gives_each_hook_its_own_settings() -> None:
    ctx = HookContext(
        subject="s",
        task_name="t",
        task_settings={},
        session_paths={},
        services={"push": {"url": "http://example.invalid/"}},
        hooks_settings={PATH: {"timeout_s": 5}},
    )
    ctx.enter(_Hook())
    assert ctx.hook_settings == {"timeout_s": 5}
    ctx.enter(TaskHook())
    assert ctx.hook_settings == {}


def test_calibration_times_lose_their_zone_as_v2_wrote_them() -> None:
    aware = datetime(2026, 6, 8, 10, 0, tzinfo=timezone(timedelta(hours=2)))
    v2 = run_v3._v2_time(aware.isoformat())
    assert datetime.fromisoformat(v2).tzinfo is None
    assert datetime.fromisoformat(v2) == aware.astimezone().replace(tzinfo=None)
    assert run_v3._v2_time(None) == ""


def _args(*extra: str) -> dict:
    return parse_args(
        [
            "run",
            "-t",
            "task-a",
            "-s",
            "_test_subject",
            "--setup",
            "setup-a",
            "-cd",
            "tree",
            *extra,
        ]
    )


def test_the_cli_takes_the_tree_and_the_runs_files() -> None:
    args = _args("-f", "a.yaml", "--file", "b.yaml")
    assert (args["config_dir"], args["files"]) == ("tree", ["a.yaml", "b.yaml"])
    check_v3_args(args)


def test_the_mode_and_the_metadata_have_one_flag_each() -> None:
    args = _args("--mode", "probe", "--meta", "a=1", "b=2", "--meta", "c=3")
    assert args["task_mode"] == "probe"
    assert args["metadata_list"] == ["a=1", "b=2", "c=3"]


def test_every_ts_flag_is_kept() -> None:
    args = _args("-ts", "a=1", "b=2", "-ts", "c=3")
    assert args["task_settings_overrides"] == ["a=1", "b=2", "c=3"]


def test_the_cli_takes_host_values_for_one_run() -> None:
    args = _args(
        "--host-set", "paths.data=/d", "--host-set", "services.labwatch.url=https://x"
    )
    assert args["host_set"] == ["paths.data=/d", "services.labwatch.url=https://x"]
    check_v3_args(args)


@pytest.mark.parametrize(
    "flag",
    [
        "--v3",
        "--v3-file",
        "--v3-migrate",
        "--task-mode",
        "-m",
        "-b",
        "-p",
        "--port-scale",
        "--port-stage",
        "-ct",
        "-cc",
    ],
)
def test_a_removed_run_flag_names_what_replaces_it(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as stop:
        run_cli(["run", "-t", "task-a", "--setup", "s", flag, "x"])
    assert stop.value.code == 2
    err = capsys.readouterr().err.strip()
    assert err.startswith(f"msw run: {flag} was removed; ")
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        (["-bCOM9"], "-b"),
        (["-pCOM9"], "-p"),
        (["-mfoo=bar"], "-m"),
        (["-cttask.yaml"], "-ct"),
        (["-cccams.yaml"], "-cc"),
        (["--port-bpod=COM9"], "--port-bpod"),
    ],
)
def test_a_removed_flag_glued_to_its_value_names_what_replaces_it(
    argv: list[str], flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as stop:
        run_cli(["run", "-t", "task-a", "--setup", "s", *argv])
    assert stop.value.code == 2
    err = capsys.readouterr().err.strip()
    assert err.startswith(f"msw run: {flag} was removed; ")
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize(
    "argv", [["--host", "openephys:oe.example"], ["--host=openephys:oe.example"]]
)
def test_an_address_in_host_exits_2_in_one_line_without_the_banner(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as stop:
        run_cli(["run", "-t", "task-a", "--setup", "s", *argv])
    assert stop.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # no banner
    assert captured.err.strip() == (
        "msw run: --host TYPE:URL was removed; give --host openephys and "
        "services.openephys.url in the host file (or --host-set "
        "services.openephys.url=URL)"
    )


def test_the_action_refuses_a_glued_port_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as stop:
        run_cli(["action", "--setup", "s", "-bCOM9", "bpod", "valve_pulse"])
    assert stop.value.code == 2
    err = capsys.readouterr().err.strip()
    assert err.startswith("msw action: -b was removed; ")
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("services.labwatch.token=abc", "secrets are never given on the command line"),
        ("paths.data", "expected KEY=VALUE"),
    ],
)
def test_a_bad_host_value_is_refused_before_the_run(value: str, message: str) -> None:
    from murineshiftwork.cli.evaluate import V3ArgsError

    with pytest.raises(V3ArgsError, match=message):
        check_v3_args(_args("--host-set", value))


def test_an_address_in_host_is_refused_for_the_host_file() -> None:
    from murineshiftwork.cli.evaluate import V3ArgsError

    check_v3_args(_args("--host", "openephys"))
    with pytest.raises(V3ArgsError) as info:
        check_v3_args(_args("--host", "openephys:oe.example:37497"))
    assert str(info.value) == (
        "--host openephys:URL is not taken: give --host openephys and "
        "--host-set services.openephys.url=URL"
    )


def test_a_run_needs_a_setup() -> None:
    with pytest.raises(ValueError, match="--setup is required"):
        check_v3_args({**_args(), "setup": ""})


@pytest.mark.parametrize(
    "change",
    [{"subject": "m0001"}, {"task": "_calibration_liquid_static"}],
    ids=["real-subject", "calibration-task"],
)
def test_real_subjects_and_calibration_tasks_run(change: dict) -> None:
    check_v3_args({**_args(), **change})  # state goes through state updates


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"has_tree": True}, ("tree", "default")),
        ({"has_tree": False}, ("return", "default")),
        ({"has_tree": True, "policy": "return"}, ("return", "host policy")),
        ({"has_tree": True, "policy": "return", "cli": "tree"}, ("tree", "--state-to")),
        ({"has_tree": True, "cli": "tree", "request": True}, ("return", "request")),
    ],
)
def test_where_state_goes(given: dict, expected: tuple[str, str]) -> None:
    assert run_v3.state_write_target(**given) == expected


def test_state_cannot_go_to_a_tree_the_run_has_not() -> None:
    with pytest.raises(run_v3.RunV3Error, match="needs a config tree"):
        run_v3.state_write_target(has_tree=False, cli="tree")


def test_a_config_needs_a_tree_or_files() -> None:
    with pytest.raises(run_v3.RunV3Error, match="give the config tree"):
        run_v3.V3Config(None)


def test_a_refused_run_prints_the_reason_not_a_traceback(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as stop:
        run_cli(
            [
                "run",
                "-t",
                "_test_minimal_task",
                "-s",
                "_test_subject",
                "--setup",
                "s",
                "-cd",
                str(tmp_path),
            ]
        )
    assert stop.value.code == 1
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "refused" in record.getMessage()
    assert "is not a schema 3 config tree" in record.getMessage()
    assert record.exc_info is None  # no traceback


def test_a_missing_tree_or_extra_file_is_named(tmp_path) -> None:
    with pytest.raises(run_v3.RunV3Error, match="not a schema 3 config tree"):
        run_v3.V3Config(tmp_path / "missing")
    (tmp_path / "setups").mkdir()
    with pytest.raises(run_v3.RunV3Error, match=r"-f .*x\.yaml: file not found"):
        run_v3.V3Config(tmp_path, extra_files=[tmp_path / "x.yaml"])


# -ts: run-level overrides through the alias table


_TABLE = {
    "common": {
        "config_dir": {"status": "derived-at-bind", "from": ["host.paths.config"]},
        "calibration_file_stage": {"status": "dropped", "reason": "legacy file"},
        "barcode_bit_duration_ms": {
            "status": "renamed",
            "to": "settings.barcode.bit_duration_s",
            "convert": "ms_to_s",
        },
        "required_devices": {"status": "moved", "to": "task.requires"},
    },
    "tasks": {
        "t": {"moved": ["n_max_trials", "stop.max_trials.value"]},
        "flush": {
            "procedure": "flush",
            "procedure_moved": ["N_FLUSH_CYCLES"],
            "keys": {
                "VALVE_NUMBERS": {
                    "status": "renamed",
                    "to": "procedures.flush.settings.valves",
                    "levels": "modes",
                    "bind": {"rule": "box_valves"},
                }
            },
        },
    },
}


def _overrides(task: str, *items: str) -> dict:
    from murineshiftwork.logic.migrate.aliases import AliasTable
    from murineshiftwork.logic.run_v3 import run_overrides

    return run_overrides(AliasTable(_TABLE), task, items)


def test_ts_keys_land_where_the_package_keys_land_typed_as_v2() -> None:
    assert _overrides(
        "t", "n_max_trials=5", "stop.max_trials.value=200", "barcode_bit_duration_ms=10"
    ) == {
        "tasks": {"t": {"n_max_trials": 5, "stop": {"max_trials": {"value": 200}}}},
        "barcode": {"bit_duration_s": 0.01},
    }


def test_ts_on_a_procedure_sets_the_procedure() -> None:
    assert _overrides("flush", "N_FLUSH_CYCLES=3") == {
        "procedures": {"flush": {"N_FLUSH_CYCLES": 3}}
    }


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ("FIT_MODEL=linear", "FIT_MODEL: no alias for t; no close match"),
        ("config_dir=/x", "config_dir: derived at bind from host.paths.config"),
        ("calibration_file_stage=x", "calibration_file_stage: not carried"),
        ("required_devices=[bpod]", "required_devices: task metadata"),
    ],
)
def test_ts_keys_with_no_schema3_setting_are_refused(item: str, message: str) -> None:
    from murineshiftwork.logic.run_v3 import RunV3Error

    with pytest.raises(RunV3Error, match=f"-ts refused: {message}"):
        _overrides("t", item)


def test_overlapping_ts_keys_are_refused() -> None:
    from murineshiftwork.logic.run_v3 import RunV3Error

    with pytest.raises(RunV3Error, match="overlaps"):
        _overrides("t", "stop=1", "stop.max_trials.value=2")


def test_ts_becomes_the_requests_run_level() -> None:
    from murineshiftwork.logic.migrate.equivalence import Equivalence

    bridge = Equivalence.__new__(Equivalence)
    from murineshiftwork.logic.migrate.aliases import AliasTable

    bridge.table = AliasTable(_TABLE)
    bridge.document = SimpleNamespace(subjects={})
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    request = bridge.request(combo, overrides=_overrides("t", "n_max_trials=5"))
    assert request.overrides == {"tasks": {"t": {"n_max_trials": 5}}}


def _bridge() -> Any:
    from murineshiftwork.logic.migrate.aliases import AliasTable
    from murineshiftwork.logic.migrate.equivalence import Equivalence

    bridge = Equivalence.__new__(Equivalence)
    bridge.table = AliasTable(_TABLE)
    bridge.document = SimpleNamespace(subjects={})
    return bridge


def test_ts_takes_schema_3_paths_and_the_tasks_v2_keys() -> None:
    v2, schema3 = run_v3.split_task_settings(
        AliasTable(_TABLE),
        "t",
        ["n_max_trials=5", "barcode.bits=20", "window.size=3", "tasks.t.x=1"],
    )
    assert v2 == ["n_max_trials=5"]
    assert schema3 == ["barcode.bits=20", "window.size=3", "tasks.t.x=1"]


def test_ts_v2_keys_and_schema_3_paths_are_one_run_level() -> None:
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    items = ["n_max_trials=5", "barcode.bits=20", "window.size=3"]
    request = run_v3.task_settings_request(_bridge(), combo, items, state_basis="r1")
    assert request.overrides == {
        "tasks": {"t": {"n_max_trials": 5, "window": {"size": 3}}},
        "barcode": {"bits": 20},
    }
    assert list(request.sets) == items  # recorded as given
    assert request.state_basis == "r1"


def test_a_ts_set_naming_a_level_is_refused() -> None:
    from murineshiftwork.config.errors import ConfigError

    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    with pytest.raises(ConfigError, match="names no level"):
        run_v3.task_settings_request(_bridge(), combo, ["setup:barcode.bits=20"])


def _table_with_nested_barcode() -> AliasTable:
    tasks: dict[str, Any] = dict(_TABLE["tasks"])  # type: ignore[call-overload]
    tasks["t"] = {
        "moved": ["n_max_trials", "stop.max_trials.value"],
        "keys": {
            "barcode.bit_duration_ms": {
                "status": "renamed",
                "to": "settings.barcode.bit_duration_s",
                "convert": "ms_to_s",
            }
        },
    }
    return AliasTable({**_TABLE, "tasks": tasks})


def test_a_v2_key_under_a_core_prefix_converts_as_its_flat_form() -> None:
    bridge = _bridge()
    bridge.table = _table_with_nested_barcode()
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    request = run_v3.task_settings_request(
        bridge, combo, ["barcode.bit_duration_ms=40"]
    )
    assert request.overrides == {"barcode": {"bit_duration_s": 0.04}}


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ("barcode.nonexistent=1", "barcode.nonexistent: not a settings key; nearest"),
        ("cameras.foo=1", "cameras.foo: not a settings key"),
        ("sound.reward.amplitde=0.5", "nearest: sound.<name>.amplitude"),
        ("barcode.bits.x=1", "barcode.bits.x: not a settings key"),
    ],
)
def test_an_unknown_core_settings_key_is_refused_in_one_line(
    item: str, message: str
) -> None:
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    with pytest.raises(run_v3.RunV3Error, match="-ts refused: ") as info:
        run_v3.task_settings_request(_bridge(), combo, [item])
    assert message in str(info.value)
    assert "\n" not in str(info.value)


@pytest.mark.parametrize(
    "item",
    ["sound.reward.amplitude=0.5", "hooks.h.anything=1", "cameras.record.video=true"],
)
def test_known_core_settings_keys_pass(item: str) -> None:
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    run_v3.task_settings_request(_bridge(), combo, [item])


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ("cameras.record.cameras=top", "settings.cameras.record.cameras: Input should"),
        ("barcode.bits=-1", "settings.barcode.bits: Input should be greater than 0"),
        ("barcode_bit_duration_ms=-1", "settings.barcode.bit_duration_s"),
    ],
)
def test_a_settings_value_the_rules_refuse_is_one_line(item: str, message: str) -> None:
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    with pytest.raises(run_v3.RunV3Error, match="-ts refused: ") as info:
        run_v3.task_settings_request(_bridge(), combo, [item])
    assert message in str(info.value)
    assert "\n" not in str(info.value)


def test_a_camera_list_takes_the_flow_form_the_shell_leaves() -> None:
    from murineshiftwork.logic.task_settings import parse_key_value_list

    assert parse_key_value_list(["record_cameras=[top, side]"]) == {
        "record_cameras": ["top", "side"]
    }
    assert parse_key_value_list(["x=['top']", "y=[1, 2]", "z=[oops"]) == {
        "x": ["top"],
        "y": [1, 2],
        "z": "[oops",
    }


def test_unmapped_settings_can_be_limited_to_the_run_level() -> None:
    from murineshiftwork.config.run import Source

    from murineshiftwork.logic.run_v3 import unmapped_settings

    run = _run_with(
        {"tasks": {"t": {"typo_tree": 1, "typo_ts": 2}}},
        {
            "/settings/tasks/t/typo_tree": Source(level="setup", origin="s.yaml"),
            "/settings/tasks/t/typo_ts": Source(level="run", origin="cli:--set"),
        },
    )
    lines = unmapped_settings(AliasTable(_TABLE), "t", run, level="run")
    assert len(lines) == 1 and "typo_ts" in lines[0]


def test_the_session_records_where_its_data_went() -> None:
    from types import SimpleNamespace

    from murineshiftwork.logic.run_v3 import PreparedRun, config_block

    run = SimpleNamespace(
        schema_version=3,
        config_schema_minor=0,
        payload_sha256="p",
        source=SimpleNamespace(model_dump=lambda **_: {}),
        resolved_by={},
        run_id="r",
    )
    request = SimpleNamespace(files=())
    prepared = PreparedRun(request, run, None, {}, None, data_dir="/d", data_from="-o")
    assert config_block(prepared, "b")["data_dir"] == {"path": "/d", "from": "-o"}


def test_the_tree_source_is_its_git_revision_and_dirty_state(tmp_path) -> None:
    import subprocess

    from murineshiftwork.logic.run_v3 import state_dirty, tree_source

    assert tree_source(tmp_path).kind == "dir"
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "setups").mkdir()
    (tmp_path / "setups" / "a.yaml").write_text("x: 1\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "c", "--no-gpg-sign"], check=True)
    clean = tree_source(tmp_path)
    assert (clean.kind, clean.dirty, len(clean.revision)) == ("git", False, 40)
    assert state_dirty(tmp_path) is False
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "s.yaml").write_text("y: 1\n")
    assert tree_source(tmp_path).dirty is False  # runs write state/
    assert state_dirty(tmp_path) is True
    (tmp_path / "setups" / "a.yaml").write_text("x: 2\n")
    assert tree_source(tmp_path).dirty is True
    assert state_dirty(tmp_path / "missing") is None


def test_the_config_block_records_extra_files_and_the_migration(tmp_path) -> None:
    from types import SimpleNamespace

    from murineshiftwork.config.request import FileRef

    from murineshiftwork.logic.run_v3 import PreparedRun, _file_ref, config_block

    extra = tmp_path / "x.yaml"
    extra.write_bytes(b"a: 1\n")
    ref = _file_ref(extra)
    assert ref == FileRef(path=str(extra), sha256=ref.sha256) and len(ref.sha256) == 64
    run = SimpleNamespace(
        schema_version=3,
        config_schema_minor=0,
        payload_sha256="p",
        source=SimpleNamespace(model_dump=lambda **_: {}),
        resolved_by={},
        run_id="r",
    )
    request = SimpleNamespace(files=(ref,))
    migrate = {"path": "/m", "map_sha256": "a", "aliases_sha256": "b"}
    block = config_block(
        PreparedRun(request, run, None, {}, None, migrate=migrate), "b"
    )
    assert block["files"] == [{"path": str(extra), "sha256": ref.sha256}]
    assert (block["schema_version"], block["schema_minor"]) == (3, 0)
    assert block["migrate"] == migrate
    assert "state_dirty" not in block["source"]
    block = config_block(
        PreparedRun(request, run, None, {}, None, state_dirty=True), "b"
    )
    assert block["source"] == {"state_dirty": True}


def _run_with(settings: dict, provenance: dict | None = None) -> Any:
    return SimpleNamespace(settings=settings, provenance=provenance or {})


def test_task_settings_the_table_cannot_carry_are_refused() -> None:
    from murineshiftwork.config.run import Source

    from murineshiftwork.logic.migrate.aliases import AliasTable
    from murineshiftwork.logic.run_v3 import RunV3Error, _refuse_unmapped

    run = _run_with(
        {
            "tasks": {
                "t": {"n_max_trial": 5, "stop": {"max_trials": {"value": 3}}},
                "other": {"anything": 1},
            },
            "barcode": {"bit_duration_s": 0.01},
        },
        {
            "/settings/tasks/t/n_max_trial": Source(
                level="setup", origin="setups/s.yaml", line=7
            )
        },
    )
    with pytest.raises(RunV3Error) as info:
        _refuse_unmapped(AliasTable(_TABLE), "t", run)
    assert str(info.value) == (
        "settings refused (the task would not see them): "
        "settings.tasks.t.n_max_trial (setups/s.yaml:7): t has no such setting; "
        "nearest: n_max_trials"
    )


def test_mapped_derived_and_dropped_task_settings_pass() -> None:
    from murineshiftwork.logic.migrate.aliases import AliasTable
    from murineshiftwork.logic.run_v3 import unmapped_settings

    table = AliasTable(
        {
            **_TABLE,
            "tasks": {
                **_TABLE["tasks"],
                "t": {
                    "moved": ["n_max_trials"],
                    "keys": {
                        "old_key": {"status": "dropped", "reason": "unused"},
                        "port": {
                            "status": "derived-at-bind",
                            "from": ["settings.tasks.t.port_name"],
                        },
                    },
                },
            },
        }
    )
    run = _run_with(
        {"tasks": {"t": {"n_max_trials": 5, "old_key": 1, "port_name": "a", "e": {}}}}
    )
    assert unmapped_settings(table, "t", run) == []


def test_procedure_settings_the_table_cannot_carry_are_refused() -> None:
    from murineshiftwork.logic.migrate.aliases import AliasTable
    from murineshiftwork.logic.run_v3 import unmapped_settings

    run = _run_with({"procedures": {"flush": {"N_FLUSH_CYCLES": 3, "N_FLUSH": 1}}})
    assert unmapped_settings(AliasTable(_TABLE), "flush", run) == [
        "settings.procedures.flush.N_FLUSH (?): flush has no such setting; "
        "nearest: N_FLUSH_CYCLES"
    ]


def test_ts_names_the_nearest_key() -> None:
    from murineshiftwork.logic.run_v3 import RunV3Error

    with pytest.raises(
        RunV3Error, match="n_max_trial: no alias for t; nearest: n_max_trials"
    ):
        _overrides("t", "n_max_trial=3")


def test_the_data_dir_is_minus_o_then_the_host_then_the_v2_default(
    tmp_path, monkeypatch
) -> None:
    from murineshiftwork.logic.run_v3 import data_dir

    monkeypatch.setenv("MSW_DATA_DIR", str(tmp_path / "v2"))
    host = SimpleNamespace(paths={"data": "/host"}, host_set={})
    assert data_dir(host, str(tmp_path / "o")) == (str(tmp_path / "o"), "-o")
    assert data_dir(host) == ("/host", "host")
    cli = SimpleNamespace(
        paths={"data": "/cli"}, host_set={"paths.data": "cli:--host-set"}
    )
    assert data_dir(cli) == ("/cli", "--host-set")
    none = SimpleNamespace(paths={}, host_set={})
    assert data_dir(none) == (str(tmp_path / "v2"), "v2 default")


def test_the_start_summary_names_state_and_each_essential_override() -> None:
    from types import SimpleNamespace

    from murineshiftwork.config.provenance import Override, ValueOrigin

    from murineshiftwork.logic.run_v3 import PreparedRun, config_block, summary_lines

    override = Override(
        pointer="/devices/bpod/port",
        value="COM9",
        origin=ValueOrigin(kind="config", level="machine", file="rig.yaml", line=4),
        replaced=(
            ValueOrigin(
                kind="config",
                level="machine",
                file="machines/m.yaml",
                line=9,
                value="COM6",
            ),
        ),
    )
    run = SimpleNamespace(
        task=SimpleNamespace(name="t"),
        procedure=None,
        mode="short",
        subject=SimpleNamespace(name="s1"),
        setup=SimpleNamespace(name="setup-a"),
        schema_version=3,
        config_schema_minor=0,
        payload_sha256="p",
        source=SimpleNamespace(model_dump=lambda **_: {}),
        resolved_by={},
        run_id="r",
    )
    request = SimpleNamespace(files=(), sets=("barcode.bits=20",))
    prepared = PreparedRun(
        request,
        run,
        None,
        {},
        None,
        tree="/cfg",
        overrides=(override,),
        state_write="return",
        state_write_from="--state-to",
        state_source="state/s1.yaml",
    )
    lines = summary_lines(prepared)
    assert lines[0] == "run: setup setup-a subject s1 t mode short"
    assert "state: from state/s1.yaml; written to return (--state-to)" in lines
    assert any(
        "/devices/bpod/port = 'COM9'" in line and "'COM6'" in line for line in lines
    )
    block = config_block(prepared, "b")
    assert (block["state_write"], block["overrides"]) == ("return", 1)


def test_ts_takes_a_path_from_the_settings_root() -> None:
    v2, schema3 = run_v3.split_task_settings(
        AliasTable(_TABLE),
        "t",
        ["settings.barcode.bits=20", "settings.tasks.t.x=1", "settings.n_max_trials=5"],
    )
    assert v2 == ["n_max_trials=5"]
    assert schema3 == ["barcode.bits=20", "tasks.t.x=1"]
    combo = {"setup": "s", "subject": "_test_x", "task": "t", "mode": None}
    request = run_v3.task_settings_request(
        _bridge(), combo, ["settings.barcode.bits=20"]
    )
    assert request.overrides == {"barcode": {"bits": 20}}
    assert list(request.sets) == ["settings.barcode.bits=20"]  # as given


def test_a_typo_in_a_schema_3_path_is_hinted_with_a_schema_3_path() -> None:
    from murineshiftwork.logic.run_v3 import unmapped_settings

    run = _run_with({"tasks": {"t": {"barcod": {"bit_duration_s": 0.03}}}})
    [line] = unmapped_settings(AliasTable(_TABLE), "t", run)
    assert line.endswith("nearest: barcode.bit_duration_s")
    run = _run_with({"tasks": {"t": {"stop": {"max_trialz": {"value": 3}}}}})
    [line] = unmapped_settings(AliasTable(_TABLE), "t", run)
    assert line.endswith("nearest: stop.max_trials.value")
    run = _run_with({"tasks": {"t": {"zzz_qqq": 1}}})
    [line] = unmapped_settings(AliasTable(_TABLE), "t", run)
    assert line.endswith("no close match")
    run = _run_with({"tasks": {"t": {"max_trials": {"value": 3}}}})
    [line] = unmapped_settings(AliasTable(_TABLE), "t", run)
    assert line.endswith("nearest: stop.max_trials.value")


def _typed_bridge(
    settings: dict, procedure: bool = False, modes: dict | None = None
) -> Any:
    bridge = _bridge()
    bridge.packages = {
        "flush" if procedure else "t": SimpleNamespace(
            settings=settings, modes=modes or {}
        )
    }
    return bridge


def test_a_flush_valve_list_is_a_run_value_of_the_procedure() -> None:
    """VALVE_NUMBERS is carried from modes only (the box's valves otherwise); a run's
    -ts sets it as a mode does."""
    for item in ("VALVE_NUMBERS=[3,1]", "VALVE_NUMBERS=3,1"):
        valves = _overrides("flush", item)["procedures"]["flush"]["valves"]
        assert list(valves) == [3, 1]


def test_a_flush_valve_list_of_the_wrong_kind_is_refused() -> None:
    bridge = _typed_bridge(
        {"cycles": 1}, procedure=True, modes={"fill": {"valves": [2, 1, 6]}}
    )
    for value in (3, "abc", [1, "x"]):
        request = SimpleNamespace(
            overrides={"procedures": {"flush": {"valves": value}}}
        )
        with pytest.raises(run_v3.RunV3Error) as info:
            run_v3.check_set_types(bridge, "flush", request)
        assert str(info.value) == (
            f"-ts settings.procedures.flush.valves={value!r}: a list of numbers "
            "expected (the task's mode 'fill' has [2, 1, 6])"
        )
    request = SimpleNamespace(overrides={"procedures": {"flush": {"valves": [7]}}})
    run_v3.check_set_types(bridge, "flush", request)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (
            "settings.procedures.flush.settings.valves=[6,2]",
            "procedures.flush.valves=[6,2]",
        ),
        ("procedures.flush.settings.valves=[6,2]", "procedures.flush.valves=[6,2]"),
        ("tasks.t.settings.stop.enabled=true", "tasks.t.stop.enabled=true"),
        ("settings.tasks.t.x=1", "tasks.t.x=1"),
        ("valves=[6,2]", "valves=[6,2]"),
    ],
)
def test_a_path_as_the_config_writes_it_is_the_settings_path(
    item: str, expected: str
) -> None:
    assert run_v3._without_settings_root(item) == expected


@pytest.mark.parametrize(
    ("value", "kind"),
    [("abc", "a number"), (True, "a number"), ([1], "a number")],
)
def test_a_ts_value_of_the_wrong_kind_is_refused(value: Any, kind: str) -> None:
    bridge = _typed_bridge({"tasks": {"t": {"stop": {"max_trials": {"value": 200}}}}})
    request = SimpleNamespace(
        overrides={"tasks": {"t": {"stop": {"max_trials": {"value": value}}}}}
    )
    with pytest.raises(run_v3.RunV3Error) as info:
        run_v3.check_set_types(bridge, "t", request)
    message = str(info.value)
    assert message.startswith("-ts settings.tasks.t.stop.max_trials.value=")
    assert f"{kind} expected (the task's default is 200)" in message
    assert "\n" not in message


def test_a_ts_value_of_the_right_kind_passes() -> None:
    bridge = _typed_bridge(
        {"barcode": {"bit_duration_s": 0.05, "on": True}, "tasks": {"t": {"n": 1}}}
    )
    request = SimpleNamespace(
        overrides={
            "barcode": {"bit_duration_s": 3, "on": False},
            "tasks": {"t": {"n": 2.5, "new_key": "x"}},
        }
    )
    run_v3.check_set_types(bridge, "t", request)


def test_a_procedure_ts_value_is_checked_against_its_flat_default() -> None:
    bridge = _typed_bridge({"N_FLUSH_CYCLES": 3}, procedure=True)
    request = SimpleNamespace(
        overrides={"procedures": {"flush": {"N_FLUSH_CYCLES": "x"}}}
    )
    with pytest.raises(run_v3.RunV3Error, match="a number expected"):
        run_v3.check_set_types(bridge, "flush", request)


def test_a_ts_value_that_cannot_be_converted_is_refused() -> None:
    with pytest.raises(run_v3.RunV3Error, match="cannot be converted"):
        _overrides("t", "barcode_bit_duration_ms=abc")


def test_the_run_tree_is_the_config_path_of_the_run(tmp_path) -> None:
    bound = SimpleNamespace(paths={"config": "/host/tree", "data": "/d"})
    assert run_v3._host_paths(bound, tmp_path) == {
        "config": str(tmp_path),
        "data": "/d",
    }
    assert run_v3._host_paths(bound, None)["config"] == "/host/tree"
    assert run_v3._host_paths(SimpleNamespace(paths={}), None) == {"config": ""}


_PACKAGE_ONLY_TREE = {
    "machines/rig-a.yaml": """\
schema_version: 3
machines:
  rig-a:
    namespace: msw
    devices:
      bpod: {type: bpod, port: COM1}
    boxes:
      box-a: {}
""",
    "setups/setup-a.yaml": """\
schema_version: 3
setups:
  setup-a:
    machine: rig-a
    uses: {bpod: bpod, box: box-a}
tasks:
  task-b:
    settings:
      reward: 4
""",
    "tasks/task-a.yaml": """\
schema_version: 3
tasks:
  task-a:
    settings:
      reward: 2
""",
    ".msw/aliases.yaml": """\
alias_version: 1
common: {}
tasks:
  task-a:
    keys:
      reward: {status: renamed, to: settings.tasks.task-a.reward}
  task-b:
    keys:
      reward: {status: renamed, to: settings.tasks.task-b.reward}
""",
}


def test_a_setup_check_knows_the_tasks_of_the_installed_packages(tmp_path) -> None:
    # task-b has no file in the tree (its package brings it); the setup overlays it
    from murineshiftwork.config.host import parse_host_file

    root = tmp_path / "tree"
    for rel, text in _PACKAGE_ONLY_TREE.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    config = run_v3.V3Config(root, aliases=root / ".msw" / "aliases.yaml")
    host = parse_host_file(
        {"schema_version": 3, "machine": "rig-a", "paths": {"data": str(tmp_path)}}
    )
    groups, bound = config.setup_check("setup-a", host=host)
    assert groups == []
    assert bound.run.setup.name == "setup-a"


def test_a_procedure_name_finds_the_task_that_runs_it() -> None:
    table = AliasTable(
        {
            "tasks": {
                "_cal_static": {"procedure": "calibrate_static"},
                "_flush_a": {"procedure": "flush"},
                "_flush_b": {"procedure": "flush"},
                "t": {},
            }
        }
    )
    installed = {"_cal_static", "_flush_a", "_flush_b", "t"}
    assert (
        run_v3.task_of_procedure(table, "calibrate_static", installed) == "_cal_static"
    )
    assert run_v3.task_of_procedure(table, "flush", {"_flush_a", "t"}) == "_flush_a"
    assert run_v3.task_of_procedure(table, "flush", installed) is None  # not chosen
    assert run_v3.task_of_procedure(table, "calibrate_static", {"t"}) is None
    assert run_v3.task_of_procedure(table, "t", installed) is None


def test_minus_t_takes_a_procedure_name_and_a_task_name_wins(monkeypatch) -> None:
    from murineshiftwork.cli import evaluate

    table = AliasTable({"tasks": {"_cal_static": {"procedure": "calibrate_static"}}})
    config = SimpleNamespace(bridge=SimpleNamespace(table=table))
    monkeypatch.setattr(
        evaluate, "list_available_tasks", lambda: ["_cal_static", "calibrate_static_x"]
    )
    args = {"task": "calibrate_static"}
    evaluate._procedure_task(args, config)
    assert args["task"] == "_cal_static"
    args = {"task": "_cal_static"}
    evaluate._procedure_task(args, config)
    assert args["task"] == "_cal_static"
    args = {"task": "unknown"}
    evaluate._procedure_task(args, config)
    assert args["task"] == "unknown"


def test_a_subject_identity_the_namespace_refuses_is_one_line() -> None:
    from murineshiftwork.config.models import Identity
    from murineshiftwork.namespace.in_use import builtin_namespace

    namespace = builtin_namespace("msw")
    subjects = {
        "s001": SimpleNamespace(identity=Identity(animal_id="m1", tag_id="t1")),
        "s002": SimpleNamespace(identity=Identity(animal_id="m1", tag_id="..")),
    }
    config = SimpleNamespace(
        bridge=SimpleNamespace(document=SimpleNamespace(subjects=subjects))
    )
    with pytest.raises(run_v3.RunV3Error) as info:
        run_v3.subject_of_run(config, "s002", namespace)
    message = str(info.value)
    assert message.startswith("subject s002: tag_id '..' does not match")
    assert message.endswith("fix its identity") and "\n" not in message
