"""v2 commands pointed at a schema 3 config tree: one line, exit 1, nothing written."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from murineshiftwork.cli import run_cli
from murineshiftwork.logic.config.io import is_schema3_tree

WRITES = "is a schema 3 config tree; this command writes v2 files. Use the schema 3 tools (msw config ... --v3)"
READS = "is a schema 3 config tree: use --v3"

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


@pytest.mark.parametrize(
    "argv",
    [
        ["subject", "add", "-s", "_test_new"],
        ["subject", "rename", "-s", "s001_m0001", "--new-name", "x"],
        ["subject", "remove", "-s", "s001_m0001"],
        ["setup", "create", "setup-y"],
        ["setup", "rename", "setup-x", "--new-name", "setup-y"],
        ["config", "upgrade", "--all", "--yes"],
        ["config", "migrate-subjects"],
        ["tasks", "init-configs"],
        ["configs", "archive", "subjects/s001_m0001.yaml"],
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_v2_writers_refuse_a_schema3_tree(tree, caplog, argv) -> None:
    before = _snapshot(tree)
    message = _refused([*argv, "-cd", str(tree)], caplog)
    assert message == f"msw {argv[0]} refused: {tree} {WRITES}"
    assert _snapshot(tree) == before


def test_init_refuses_a_schema3_tree(tree, caplog) -> None:
    before = _snapshot(tree)
    assert _refused(["init", str(tree)], caplog).endswith(f"{tree} {WRITES}")
    assert _snapshot(tree) == before


@pytest.mark.parametrize(
    "argv",
    [
        ["config", "validate"],
        ["config", "show", "setup", "setup-x"],
        ["doctor", "--setup", "setup-x", "--skip-hardware"],
        ["action", "bpod", "valve", "--setup", "setup-x"],
        ["calibration", "plot"],
        ["run", "-t", "task-a", "-s", "s001_m0001", "--setup", "setup-x"],
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_v2_readers_name_the_tree_and_point_to_v3(tree, caplog, argv) -> None:
    message = _refused([*argv, "-cd", str(tree)], caplog)
    assert message == f"msw {argv[0]} refused: {tree} {READS}"


def test_the_default_config_dir_is_checked_too(tree, caplog, monkeypatch) -> None:
    monkeypatch.setenv("MSW_CONFIG_DIR", str(tree))
    message = _refused(["subject", "add", "-s", "_test_new"], caplog)
    assert message.endswith(f"{tree} {WRITES}")


def test_a_v2_tree_is_not_refused(tmp_path: Path) -> None:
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
