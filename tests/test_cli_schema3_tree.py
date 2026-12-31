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

SUBJECT_V3 = "schema_version: 3\nsubjects:\n  s001: {identity: {animal_id: m0001}}\n"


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
    (root / "subjects" / "s001.yaml").write_text(SUBJECT_V3, encoding="utf-8")
    # no v2 machine config or env default reaches the tests
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config._MACHINE_CONFIG_FILE",
        tmp_path / "home" / "msw_machine.yaml",
    )
    return root


def _refused(argv: list[str], caplog: pytest.LogCaptureFixture, code: int = 1) -> str:
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as info:
        run_cli(argv)
    assert info.value.code == code
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is None  # one line, no traceback
    return errors[0].getMessage()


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
        ["run", "-t", "task-a", "-s", "s001", "--setup", "setup-x"],
        ["cameras", "check", "setup-x"],
        ["cameras", "reset", "--setup", "setup-x"],
        ["action", "bpod", "valve_pulse", "--setup", "setup-x"],
        ["calibration", "plot"],
        ["config", "validate"],
        ["config", "show", "--setup", "setup-x"],
        ["config", "where", "barcode"],
        ["tasks", "list"],
        ["tasks", "modes", "sequence"],
        ["setup", "list"],
        ["subject", "new", "-s", "_test_new"],
        ["doctor", "--setup", "setup-x", "--skip-hardware"],
        ["hardware", "check", "setup-x"],
    ],
    ids=lambda argv: " ".join(argv[:2]),
)
def test_every_command_refuses_a_v2_tree(tree, v2_tree, caplog, argv) -> None:
    before = _snapshot(v2_tree)
    # the check commands give 2 for a config error, as their help says
    code = 2 if argv[0] in ("hardware", "cameras") else 1
    message = _refused([*argv, "-cd", str(v2_tree)], caplog, code)
    assert message == f"msw {argv[0]} refused: {V2} ({v2_tree})"
    assert _snapshot(v2_tree) == before


def test_init_refuses_a_v2_tree_in_one_line(tree, v2_tree, caplog) -> None:
    message = _refused(["init", "--machine", "rig-a", "-cd", str(v2_tree)], caplog)
    assert message.endswith(f"{V2} ({v2_tree})")


def test_the_v2_default_config_dir_is_checked_too(
    tree, v2_tree, caplog, monkeypatch
) -> None:
    monkeypatch.setenv("MSW_CONFIG_DIR", str(v2_tree))
    message = _refused(["setup", "list"], caplog)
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
        ["run", "-t", "task-a", "-s", "s001", "--setup", "setup-x"], caplog
    )
    assert message.endswith(f"{V2} ({v2_tree})")


def _host_naming(tmp_path: Path, tree: Path, monkeypatch) -> None:
    host = tmp_path / "host.yaml"
    host.write_text(
        f"schema_version: 3\nmachine: rig-a\npaths:\n  config: {tree}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))


def test_a_bundle_run_reads_no_tree(tree, v2_tree, monkeypatch, tmp_path) -> None:
    from murineshiftwork.cli import _check_config_tree

    bundle = tmp_path / "run.bundle.yaml"
    bundle.write_text("bundle_version: 1\n", encoding="utf-8")
    _host_naming(tmp_path, v2_tree, monkeypatch)
    monkeypatch.setenv("MSW_CONFIG_DIR", str(v2_tree))
    _check_config_tree({"command": "run", "files": [str(bundle)], "config_dir": ""})


def test_a_run_from_files_does_not_read_the_v2_lookup(
    tree, v2_tree, monkeypatch, tmp_path
) -> None:
    from murineshiftwork.cli import _check_config_tree

    monkeypatch.setenv("MSW_CONFIG_DIR", str(v2_tree))
    _check_config_tree({"command": "run", "files": ["run.yaml"], "config_dir": ""})
    # the tree an -f run is laid over is checked
    _host_naming(tmp_path, v2_tree, monkeypatch)
    with pytest.raises(Exception, match=V2):
        _check_config_tree({"command": "run", "files": ["run.yaml"], "config_dir": ""})


def test_package_listings_ignore_the_v2_lookup(tree, v2_tree, monkeypatch) -> None:
    from murineshiftwork.cli import _check_config_tree

    monkeypatch.setenv("MSW_CONFIG_DIR", str(v2_tree))
    _check_config_tree({"command": "tasks", "subcommand": "list", "config_dir": ""})
    _check_config_tree({"command": "tasks", "subcommand": "modes", "config_dir": ""})
    with pytest.raises(Exception, match=V2):
        _check_config_tree({"command": "setup", "subcommand": "list"})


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


@pytest.mark.parametrize("version", ['"3.1"', "'3.0'"])
def test_a_file_with_a_minor_version_makes_a_schema3_tree(
    tmp_path: Path, version: str
) -> None:
    (tmp_path / "subjects").mkdir()
    (tmp_path / "subjects" / "m1.yaml").write_text(
        SUBJECT_V3.replace("schema_version: 3", f"schema_version: {version}"),
        encoding="utf-8",
    )
    assert is_schema3_tree(tmp_path)
