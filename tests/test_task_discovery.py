"""Task discovery through the ``msw.tasks`` entry points: listing, name matching, task dirs."""

from __future__ import annotations

from pathlib import Path

import pytest

from murineshiftwork.cli.evaluate import get_task_dir
from murineshiftwork.cli.tasks import (
    find_task_by_name,
    list_available_tasks,
    load_task_module,
    run_tasks_list,
    run_tasks_modes,
)


def test_list_available_tasks_includes_entry_point_tasks(fake_tasks):
    assert list_available_tasks() == sorted(fake_tasks)


def test_list_available_tasks_detailed_maps_to_task_dirs(fake_tasks):
    detailed = list_available_tasks(detailed=True)
    assert {n: Path(d).resolve() for n, d in detailed.items()} == {
        n: d.resolve() for n, d in fake_tasks.items()
    }


def test_find_task_by_name_exact_and_substring(fake_tasks):
    assert find_task_by_name("_calibration_sound") == "_calibration_sound"
    assert find_task_by_name("flush") == "_test_flush_valves"  # unique substring
    assert find_task_by_name("nonexistent_xyz_task") is None


def test_find_task_by_name_ambiguous(fake_tasks):
    # "o" matches _calibration_sound and demo_sequence: first sorted, or raise on request
    assert find_task_by_name("o") == "_calibration_sound"
    with pytest.raises(ValueError, match="matches multiple tasks"):
        find_task_by_name("o", ignore_error=False)


def test_load_task_module_imports_the_entry_point(fake_tasks):
    mod = load_task_module("demo_sequence")
    assert mod.TASK_NAME == "demo_sequence"


def test_get_task_dir_returns_the_task_package_dir(fake_tasks):
    d = get_task_dir("_test_flush_valves")
    assert Path(d).resolve() == fake_tasks["_test_flush_valves"].resolve()
    assert (Path(d) / "task.yaml").is_file()


def test_get_task_dir_unknown_task_is_empty(fake_tasks):
    assert get_task_dir("nonexistent_xyz_task") == ""


def _tree(root: Path, *files: tuple[str, str]) -> Path:
    for rel, text in (
        ("machines/rig-a.yaml", "schema_version: 3\nmachines:\n  rig-a: {}\n"),
        (
            "setups/setup-a.yaml",
            "schema_version: 3\nsetups:\n  setup-a: {machine: rig-a}\n",
        ),
        *files,
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def no_host(tmp_path, monkeypatch):
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_tasks_modes_lists_the_configs_modes_with_file_and_line(
    fake_tasks, tmp_path, no_host, capsys
):
    tree = _tree(
        tmp_path / "tree",
        (
            "tasks/demo_sequence.yaml",
            "schema_version: 3\ntasks:\n  demo_sequence:\n    modes:\n"
            "      fast: {iti: {value_s: 0.2}}\n      slow: {iti: {value_s: 2.0}}\n",
        ),
    )
    run_tasks_modes(task="demo_sequence", config_dir=str(tree))
    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["fast", "[package]", "sets:", "iti"] in lines
    assert [
        "fast", "[config", "tasks/demo_sequence.yaml:5]", "sets:", "iti.value_s"
    ] in lines  # fmt: skip
    assert [
        "slow",
        "[config",
        "tasks/demo_sequence.yaml:6]",
        "sets:",
        "iti.value_s",
    ] in lines


def test_tasks_modes_without_a_config_lists_the_packages_modes(
    fake_tasks, no_host, capsys
):
    run_tasks_modes(task="demo_sequence")
    out = capsys.readouterr().out
    assert "fast" in out and "[package]" in out and "config" not in out


def test_tasks_list_marks_what_the_config_defines(
    fake_tasks, tmp_path, no_host, capsys
):
    tree = _tree(
        tmp_path / "tree",
        (
            "tasks/demo_sequence.yaml",
            "schema_version: 3\ntasks:\n  demo_sequence: {}\n",
        ),
        ("tasks/other.yaml", "schema_version: 3\ntasks:\n  other_task: {}\n"),
    )
    run_tasks_list(config_dir=str(tree))
    out = capsys.readouterr().out
    assert "  demo_sequence  [config]" in out
    assert "In the config, not installed:\n  other_task" in out


def test_tasks_list_without_a_config_lists_installed_tasks(fake_tasks, no_host, capsys):
    run_tasks_list(filter="demo")
    assert capsys.readouterr().out.split() == ["Tasks:", "demo_sequence"]


def test_tasks_init_configs_is_retired(capsys):
    from murineshiftwork.cli import run_cli

    with pytest.raises(SystemExit) as info:
        run_cli(["tasks", "init-configs", "sequence", "--force"])
    assert info.value.code == 1
    assert capsys.readouterr().err.startswith("msw tasks init-configs: retired")


def test_tasks_modes_reads_the_packages_task_v3_yaml(fake_tasks, no_host, capsys):
    (fake_tasks["demo_sequence"] / "task.v3.yaml").write_text(
        "schema_version: 3\ntasks:\n  demo_sequence:\n    modes:\n"
        "      brisk: {tasks: {demo_sequence: {iti_s: 0.3}}}\n",
        encoding="utf-8",
    )
    run_tasks_modes(task="demo_sequence")
    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["brisk", "[package]", "sets:", "tasks.demo_sequence.iti_s"] in lines
    assert not any(line and line[0] == "fast" for line in lines)
