"""Running a schema 3 config: hooks by name, the v2 setup, the CLI guards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("murineshiftwork.config.resolve")

from murineshiftwork.cli.evaluate import check_v3_args  # noqa: E402
from murineshiftwork.cli.parser import parse_args  # noqa: E402
from murineshiftwork.hooks.base import TaskHook  # noqa: E402
from murineshiftwork.hooks.context import HookContext  # noqa: E402
from murineshiftwork.logic import run_v3  # noqa: E402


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


def test_a_missing_migrate_dir_is_named(tmp_path) -> None:
    with pytest.raises(run_v3.RunV3Error, match="map.yaml not found"):
        run_v3.V3Config(tmp_path, tmp_path / "migrate")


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
            "--v3",
            "tree",
            "--v3-migrate",
            "migrate",
            *extra,
        ]
    )


def test_the_cli_takes_the_tree_migrate_dir_and_extra_files() -> None:
    args = _args("--v3-file", "a.yaml", "--v3-file", "b.yaml")
    assert (args["config_v3"], args["v3_migrate"], args["v3_files"]) == (
        "tree",
        "migrate",
        ["a.yaml", "b.yaml"],
    )
    check_v3_args(args)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"task_settings_overrides": ["n=1"]}, "-ts is not available"),
        ({"setup": ""}, "--setup is required"),
        ({"subject": "m0001"}, "test subjects"),
        ({"task": "_calibration_liquid_static"}, "calibration tasks"),
        ({"v3_migrate": ""}, "--v3-migrate is required"),
    ],
)
def test_what_v3_does_not_run_yet_is_refused(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        check_v3_args({**_args(), **change})


@pytest.mark.parametrize("name", ["calib", "liquid_static", "calibration"])
def test_a_calibration_task_is_refused_by_any_name_that_finds_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from murineshiftwork.cli import evaluate

    tasks = ["_calibration_liquid_dynamic", "_calibration_liquid_static", "sequence"]
    monkeypatch.setattr(
        evaluate,
        "find_task_by_name",
        lambda task_name: next((t for t in sorted(tasks) if task_name in t), None),
    )
    with pytest.raises(ValueError, match="calibration tasks"):
        check_v3_args({**_args(), "task": name})
