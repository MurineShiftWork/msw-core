"""Commands and the config tree they point at, before anything is read or written: a
v2 tree is refused by every command but the migrate tools; a command with no schema 3
path is refused on a schema 3 tree. One line, exit 1, nothing written."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from murineshiftwork.cli import run_cli
from murineshiftwork.logic.config.io import is_schema3_tree

NOT_YET = "not available for schema 3 yet"
V2 = "v2 config tree: run msw config migrate"

SUBJECT_V3 = "schema_version: 3\nsubjects:\n  s001_m0001: {}\n"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tree"
    for sub in ("machines", "setups", "subjects", "tasks"):
        (root / sub).mkdir(parents=True)
    (root / "machines" / "rig-a.yaml").write_text(
        "schema_version: 3\nmachines:\n  rig-a: {}\n", encoding="utf-8"
    )
    (root / "setups" / "setup-x.yaml").write_text(
        "schema_version: 3\nsetups:\n  setup-x: {machine: rig-a}\n", encoding="utf-8"
    )
    (root / "subjects" / "s001_m0001.yaml").write_text(SUBJECT_V3, encoding="utf-8")
    # no v2 machine config or env default reaches the tests
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config._MACHINE_CONFIG_FILE",
        tmp_path / "home" / "msw_machine.yaml",
    )
    return root


def _refused(argv: list[str], caplog: pytest.LogCaptureFixture) -> str:
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as info:
        run_cli(argv)
    assert info.value.code == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is None  # one line, no traceback
    return errors[0].getMessage()


V2_ONLY = [
    ["subject", "add", "-s", "_test_new"],
    ["subject", "rename", "-s", "s001_m0001", "--new-name", "x"],
    ["subject", "remove", "-s", "s001_m0001"],
    ["subject", "list"],
    ["setup", "create", "setup-y"],
    ["setup", "rename", "setup-x", "--new-name", "setup-y"],
    ["setup", "list"],
    ["config", "upgrade", "--all", "--yes"],
    ["config", "migrate-subjects"],
    ["config", "validate"],
    ["config", "show", "setup", "setup-x"],
    ["tasks", "init-configs"],
    ["tasks", "list"],
    ["tasks", "modes", "sequence"],
    ["configs", "archive", "subjects/s001_m0001.yaml"],
    ["doctor", "--setup", "setup-x", "--skip-hardware"],
    ["action", "bpod", "valve", "--setup", "setup-x"],
    ["calibration", "plot"],
]


def _name(argv: list[str]) -> str:
    # the subcommand as the refusal names it (doctor and action have none)
    return " ".join(w for w in argv[:2] if not w.startswith("-") and w != "bpod")


@pytest.mark.parametrize("argv", V2_ONLY, ids=lambda argv: " ".join(argv[:2]))
def test_a_command_without_a_schema3_path_refuses_a_schema3_tree(
    tree, caplog, argv
) -> None:
    before = _snapshot(tree)
    message = _refused([*argv, "-cd", str(tree)], caplog)
    assert message == f"msw {argv[0]} refused: msw {_name(argv)}: {NOT_YET}"
    assert _snapshot(tree) == before


@pytest.fixture
def v2_tree(tmp_path: Path) -> Path:
    root = tmp_path / "v2"
    for sub in ("setups", "subjects", "tasks"):
        (root / sub).mkdir(parents=True)
    (root / "subjects" / "m1.yaml").write_text(
        "schema_version: 2\nname: m1\n", encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    "argv",
    [
        *V2_ONLY,
        ["run", "-t", "task-a", "-s", "s001_m0001", "--setup", "setup-x"],
        ["cameras", "check", "setup-x"],
        ["cameras", "reset", "--setup", "setup-x"],
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_every_command_refuses_a_v2_tree(tree, v2_tree, caplog, argv) -> None:
    before = _snapshot(v2_tree)
    message = _refused([*argv, "-cd", str(v2_tree)], caplog)
    assert message == f"msw {argv[0]} refused: {V2} ({v2_tree})"
    assert _snapshot(v2_tree) == before


def test_init_refuses_in_one_line(tree, v2_tree, caplog) -> None:
    assert _refused(["init", str(v2_tree)], caplog).endswith(f"{V2} ({v2_tree})")
    caplog.clear()
    before = _snapshot(tree)
    assert _refused(["init", str(tree)], caplog).endswith(f"msw init: {NOT_YET}")
    assert _snapshot(tree) == before


def test_the_v2_default_config_dir_is_checked_too(
    tree, v2_tree, caplog, monkeypatch
) -> None:
    monkeypatch.setenv("MSW_CONFIG_DIR", str(v2_tree))
    message = _refused(["subject", "add", "-s", "_test_new"], caplog)
    assert message.endswith(f"{V2} ({v2_tree})")


def test_the_host_files_config_dir_is_checked(
    tree, v2_tree, caplog, monkeypatch, tmp_path
) -> None:
    host = tmp_path / "host.yaml"
    host.write_text(
        f"schema_version: 3\nmachine: rig-a\npaths:\n  config: {v2_tree}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))
    message = _refused(
        ["run", "-t", "task-a", "-s", "s001_m0001", "--setup", "setup-x"], caplog
    )
    assert message.endswith(f"{V2} ({v2_tree})")


def test_the_migrate_tools_take_a_v2_tree(v2_tree, monkeypatch) -> None:
    from murineshiftwork.cli import _check_config_tree

    for sub in ("migrate", "equivalence", "diff", "edits"):
        _check_config_tree({"command": "config", "subcommand": sub, "v2_dir": v2_tree})


def test_package_listings_work_without_a_config_dir(tree) -> None:
    from murineshiftwork.cli import _check_config_tree

    _check_config_tree({"command": "tasks", "subcommand": "list", "config_dir": ""})
    _check_config_tree({"command": "tasks", "subcommand": "defaults"})


def test_a_v2_tree_is_not_a_schema3_tree(tmp_path: Path) -> None:
    (tmp_path / "setups").mkdir()
    (tmp_path / "subjects").mkdir()
    (tmp_path / "subjects" / "m1.yaml").write_text(
        "schema_version: 2\nname: m1\n", encoding="utf-8"
    )
    assert not is_schema3_tree(tmp_path)
    assert not is_schema3_tree(tmp_path / "missing")
    assert not is_schema3_tree("")


def test_one_schema3_file_makes_a_schema3_tree(tmp_path: Path) -> None:
    (tmp_path / "subjects").mkdir()
    (tmp_path / "subjects" / "m1.yaml").write_text(
        "# written by migrate\n---\n" + SUBJECT_V3, encoding="utf-8"
    )
    assert is_schema3_tree(tmp_path)
