"""msw setup and msw subject on a schema 3 tree: listings read the config as msw run
does; writers write new tree files and state/ only, and refuse what is not clear."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.layered")

from murineshiftwork.cli import run_cli  # noqa: E402

FILES = {
    "machines/rig-a.yaml": """\
schema_version: 3
machines:
  rig-a:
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
""",
    "subjects/s001_m0001.yaml": """\
schema_version: 3
subjects:
  s001_m0001:
    identity: {subject_id: s001, project: proj-a}
""",
    "state/s001_m0001.yaml": """\
schema_version: 3
subjects:
  s001_m0001:
    state:
      tasks:
        task-a:
          curriculum:
            levels:
              default: {level: 3, updated: '2026-01-02T10:00:00'}
""",
    "tasks/task-a.yaml": "schema_version: 3\ntasks:\n  task-a:\n    settings: {window: 1}\n",
    ".msw/aliases.yaml": "alias_version: 1\ncommon: {}\ntasks:\n  task-a:\n    moved: [window]\n",
}


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tree"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    return root


def _refused(argv: list[str], caplog) -> str:
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as info:
        run_cli(argv)
    assert info.value.code == 1
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.exc_info is None and "\n" not in record.getMessage()
    return record.getMessage()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


def test_setup_list_and_show_name_the_defining_file(tree: Path, capsys) -> None:
    run_cli(["setup", "list", "-cd", str(tree)])
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("setup-a") and "machine rig-a" in line
    assert line.endswith("[setups/setup-a.yaml:3]") and "bpod=bpod" in line
    run_cli(["setup", "show", "setup-a", "-cd", str(tree)])
    out = capsys.readouterr().out
    assert out.startswith("# setups/setup-a.yaml:3\nsetup-a:\n")
    assert "# uses bpod: bpod (bpod)" in out


def test_setup_new_writes_one_file_the_tree_loads(tree: Path, capsys) -> None:
    run_cli(
        [
            "setup",
            "new",
            "setup-b",
            "--machine",
            "rig-a",
            "--use",
            "bpod=bpod",
            "-cd",
            str(tree),
        ]
    )
    path = tree / "setups" / "setup-b.yaml"
    assert capsys.readouterr().out.strip() == f"wrote {path}"
    body = yaml.safe_load(path.read_text())
    entry = body["setups"]["setup-b"]
    assert body["schema_version"] == 3
    assert (entry["machine"], entry["uses"]) == ("rig-a", {"bpod": "bpod"})
    assert entry["id"].startswith("stp-")


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["setup-a", "--machine", "rig-a"],
            "setup 'setup-a' is defined in setups/setup-a.yaml:3",
        ),
        (["setup-b", "--machine", "rig-z"], "no machine 'rig-z' in the config (rig-a)"),
        (["setup-b"], "give the setup's machine: --machine NAME"),
        (
            ["setup-b", "--machine", "rig-a", "--use", "bpod"],
            "--use bpod: ROLE=NAME expected",
        ),
    ],
)
def test_setup_new_refuses_and_writes_nothing(
    tree: Path, caplog, argv, message
) -> None:
    before = _snapshot(tree)
    assert message in _refused(["setup", "new", *argv, "-cd", str(tree)], caplog)
    assert _snapshot(tree) == before


def test_a_setup_the_tree_would_not_load_with_is_not_written(
    tree: Path, caplog
) -> None:
    before = _snapshot(tree)
    message = _refused(
        [
            "setup",
            "new",
            "setup-b",
            "--machine",
            "rig-a",
            "--use",
            "bpod=bpod-9",
            "-cd",
            str(tree),
        ],
        caplog,
    )
    assert "not written:" in message and "bpod-9" in message
    assert _snapshot(tree) == before


def test_writers_refuse_run_files(tree: Path, tmp_path: Path, caplog) -> None:
    extra = tmp_path / "run.yaml"
    extra.write_text("schema_version: 3\n", encoding="utf-8")
    message = _refused(
        ["subject", "new", "-s", "s002_m0002", "-cd", str(tree), "-f", str(extra)],
        caplog,
    )
    assert message.endswith(
        "-f files are a run's own and are not written: leave out -f"
    )


def test_subject_new_registers_the_subject_id(tree: Path) -> None:
    run_cli(
        ["subject", "new", "-s", "s002_m0002", "--project", "proj-b", "-cd", str(tree)]
    )
    entry = yaml.safe_load((tree / "subjects" / "s002_m0002.yaml").read_text())
    identity = entry["subjects"]["s002_m0002"]["identity"]
    assert (identity["subject_id"], identity["project"]) == ("s002", "proj-b")


def test_subject_new_refuses_a_name_the_config_has(tree: Path, caplog) -> None:
    message = _refused(["subject", "new", "-s", "s001_m0001", "-cd", str(tree)], caplog)
    assert message.endswith(
        "subject 's001_m0001' is defined in subjects/s001_m0001.yaml:3"
    )


def test_set_state_writes_state_like_a_run(tree: Path, capsys) -> None:
    run_cli(
        [
            "subject", "set-state", "-s", "s001_m0001", "-t", "task-a",
            "curriculum.levels.default.level=5", "-cd", str(tree),
        ]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert "/state/tasks/task-a/curriculum/levels/default/level = 5 (was 3)" in out
    assert out.strip().endswith(f"2 of 2 applied to {tree}/state")
    state = yaml.safe_load((tree / "state" / "s001_m0001.yaml").read_text())
    subject = state["subjects"]["s001_m0001"]["state"]
    level = subject["tasks"]["task-a"]["curriculum"]["levels"]["default"]
    assert level["level"] == 5 and level["updated"] != "2026-01-02T10:00:00"
    assert subject["updated"]["run_id"]  # the marker a run leaves


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["-s", "s009", "-t", "task-a", "x=1"], "no subject 's009' in the config"),
        (["-s", "s001_m0001", "-t", "task-z", "x=1"], "give a task of the config"),
        (["-s", "s001_m0001", "-t", "task-a", "x"], "x: KEY=VALUE expected"),
        (["-s", "s001_m0001", "-t", "task-a"], "give what to set: KEY=VALUE"),
    ],
)
def test_set_state_refuses_and_writes_nothing(
    tree: Path, caplog, argv, message
) -> None:
    before = _snapshot(tree)
    assert message in _refused(
        ["subject", "set-state", *argv, "-cd", str(tree)], caplog
    )
    assert _snapshot(tree) == before


def test_set_state_refuses_state_outside_state_dir(tree: Path, caplog) -> None:
    (tree / "state" / "s001_m0001.yaml").unlink()
    path = tree / "subjects" / "s001_m0001.yaml"
    path.write_text(
        path.read_text() + "    state: {tasks: {task-a: {level: 1}}}\n",
        encoding="utf-8",
    )
    message = _refused(
        [
            "subject",
            "set-state",
            "-s",
            "s001_m0001",
            "-t",
            "task-a",
            "level=2",
            "-cd",
            str(tree),
        ],
        caplog,
    )
    assert "is in subjects/s001_m0001.yaml, not in state/" in message


def test_subject_list_and_show(tree: Path, capsys) -> None:
    run_cli(["subject", "list", "-cd", str(tree)])
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("s001_m0001") and "project proj-a" in line
    assert "state state/s001_m0001.yaml" in line
    run_cli(["subject", "show", "-s", "s001_m0001", "-cd", str(tree)])
    out = capsys.readouterr().out
    assert "# state, from state/s001_m0001.yaml (revision " in out


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["setup", "create", "x"], "msw setup create: it is msw setup new"),
        (["subject", "add", "-s", "x"], "msw subject add: it is msw subject new"),
        (
            ["subject", "remove", "-s", "x"],
            "msw subject remove: remove the subject's file",
        ),
    ],
)
def test_v2_subcommands_say_what_replaces_them(
    tree: Path, caplog, argv, expected
) -> None:
    assert expected in _refused([*argv, "-cd", str(tree)], caplog)
