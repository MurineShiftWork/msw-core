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
""",
    "subjects/s001.yaml": """\
schema_version: 3
subjects:
  s001:
    identity: {animal_id: m0001, tag_id: "007", project: proj-a, aliases: [first]}
""",
    "state/s001.yaml": """\
schema_version: 3
subjects:
  s001:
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
        ["subject", "new", "-s", "s002", "-cd", str(tree), "-f", str(extra)],
        caplog,
    )
    assert message.endswith(
        "-f files are a run's own and are not written: leave out -f"
    )


def test_subject_new_registers_the_key_and_fields(tree: Path, capsys) -> None:
    run_cli(
        ["subject", "new", "-s", "s002", "--field", "animal_id=m0002",
         "--project", "proj-b", "-cd", str(tree)]
    )  # fmt: skip
    assert capsys.readouterr().out.strip().endswith("(folder s002_m0002)")
    entry = yaml.safe_load((tree / "subjects" / "s002.yaml").read_text())
    identity = entry["subjects"]["s002"]["identity"]
    assert (identity["animal_id"], identity["project"]) == ("m0002", "proj-b")
    assert "subject_id" not in identity


def test_subject_new_splits_a_folder_name(tree: Path) -> None:
    run_cli(["subject", "new", "-s", "s003_m0003_010", "-cd", str(tree)])
    text = (tree / "subjects" / "s003.yaml").read_text()
    identity = yaml.safe_load(text)["subjects"]["s003"]["identity"]
    assert (identity["animal_id"], identity["tag_id"]) == ("m0003", "010")
    assert "tag_id: '010'" in text  # a string: the leading zero stays


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["-s", "s004"], "animal_id is required by namespace"),
        (["-s", "s004", "--field", "animal_id"], "--field animal_id: NAME=VALUE"),
        (["-s", "s004_m0004", "--field", "animal_id=m5"], "animal_id is m0004 in"),
        (["-s", "s0-4"], "is not a subject id"),
    ],
)
def test_subject_new_refuses(tree: Path, caplog, argv, message) -> None:
    before = _snapshot(tree)
    assert message in _refused(["subject", "new", *argv, "-cd", str(tree)], caplog)
    assert _snapshot(tree) == before


def test_subject_new_refuses_a_name_the_config_has(tree: Path, caplog) -> None:
    message = _refused(
        ["subject", "new", "-s", "s001_m0001_007", "-cd", str(tree)], caplog
    )
    assert message.endswith("subject 's001' is defined in subjects/s001.yaml:3")


def test_set_state_writes_state_like_a_run(tree: Path, capsys) -> None:
    run_cli(
        [
            "subject", "set-state", "-s", "s001", "-t", "task-a",
            "curriculum.levels.default.level=5", "-cd", str(tree),
        ]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert "/state/tasks/task-a/curriculum/levels/default/level = 5 (was 3)" in out
    assert out.strip().endswith(f"2 of 2 applied to {tree}/state")
    state = yaml.safe_load((tree / "state" / "s001.yaml").read_text())
    subject = state["subjects"]["s001"]["state"]
    level = subject["tasks"]["task-a"]["curriculum"]["levels"]["default"]
    assert level["level"] == 5 and level["updated"] != "2026-01-02T10:00:00"
    assert subject["updated"]["run_id"]  # the marker a run leaves


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["-s", "s009", "-t", "task-a", "x=1"], "no subject 's009' in the config"),
        (["-s", "s001", "-t", "task-z", "x=1"], "give a task of the config"),
        (["-s", "s001", "-t", "task-a", "x"], "x: KEY=VALUE expected"),
        (["-s", "s001", "-t", "task-a"], "give what to set: KEY=VALUE"),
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
    (tree / "state" / "s001.yaml").unlink()
    path = tree / "subjects" / "s001.yaml"
    path.write_text(
        path.read_text() + "    state: {tasks: {task-a: {level: 1}}}\n",
        encoding="utf-8",
    )
    message = _refused(
        [
            "subject",
            "set-state",
            "-s",
            "s001",
            "-t",
            "task-a",
            "level=2",
            "-cd",
            str(tree),
        ],
        caplog,
    )
    assert "is in subjects/s001.yaml, not in state/" in message


def test_subject_list_and_show(tree: Path, capsys) -> None:
    run_cli(["subject", "list", "-cd", str(tree)])
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("s001") and "project proj-a" in line
    assert "state state/s001.yaml" in line
    run_cli(["subject", "show", "-s", "s001", "-cd", str(tree)])
    out = capsys.readouterr().out
    assert "# state, from state/s001.yaml (revision " in out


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


@pytest.mark.parametrize("name", ["s001", "s001_m0001_007", "first"])
def test_subject_commands_take_the_key_folder_name_or_alias(
    tree: Path, capsys, name: str
) -> None:
    run_cli(["subject", "show", "-s", name, "-cd", str(tree)])
    captured = capsys.readouterr()
    assert "# subjects/s001.yaml:3, folder s001_m0001_007" in captured.out
    assert ("is subject s001" in captured.err) == (name != "s001")
    run_cli(
        ["subject", "set-state", "-s", name, "-t", "task-a",
         "curriculum.levels.default.level=6", "-cd", str(tree)]
    )  # fmt: skip
    state = yaml.safe_load((tree / "state" / "s001.yaml").read_text())
    level = state["subjects"]["s001"]["state"]["tasks"]["task-a"]["curriculum"]
    assert level["levels"]["default"]["level"] == 6
    assert sorted((tree / "state").glob("*.yaml")) == [tree / "state" / "s001.yaml"]


def test_an_unknown_subject_names_the_nearest(tree: Path, caplog) -> None:
    message = _refused(
        ["subject", "show", "-s", "s001_m0001_008", "-cd", str(tree)], caplog
    )
    assert message.endswith(
        "no subject 's001_m0001_008' in the config; nearest: s001 (s001_m0001_007)"
    )


def _check_subjects(tree: Path, *argv: str) -> int:
    with pytest.raises(SystemExit) as info:
        run_cli(["config", "check-subjects", "-cd", str(tree), *argv])
    return int(info.value.code or 0)


def test_check_subjects_compares_folder_names(
    tree: Path, tmp_path: Path, capsys
) -> None:
    v2 = tmp_path / "v2"
    (v2 / "subjects").mkdir(parents=True)
    for name in ("s001_m0001_007", "s009_m0009"):
        (v2 / "subjects" / f"{name}.yaml").write_text(f"name: {name}\n")
    data = tmp_path / "data"
    for name in ("s001_m0001_007", "t01_acute_m1_2", "_test_subject"):
        (data / name).mkdir(parents=True)
    assert _check_subjects(tree, "--v2", str(v2), "--data", str(data)) == 0
    out = capsys.readouterr().out
    assert "v2 tree: 1 match, 0 mismatch, 1 not in the tree" in out
    assert "data: 1 match, 0 mismatch, 2 not in the tree" in out
    # a folder of the subject's key built otherwise is a mismatch
    (data / "s001_m0001_008").mkdir()
    assert _check_subjects(tree, "--data", str(data)) == 1
    err = capsys.readouterr().err
    assert "MISMATCH data: s001_m0001_008: subject s001 builds 's001_m0001_007'" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "give --v2 DIR, --golden DIR or --data DIR"),
        (["--data", "missing-dir"], "--data missing-dir: not a directory"),
    ],
)
def test_check_subjects_usage_exits_2_in_one_line(
    tree: Path, capsys, argv: list[str], message: str
) -> None:
    assert _check_subjects(tree, *argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"msw config check-subjects: {message}\n"


MINIMAL = """\
name: minimal
version: '1.0'
hierarchy: [subject, session, acquisition]
levels:
  subject: {template: '{subject}', regex: '(?P<subject>.+)'}
  session: {template: '{subject}__{datetime}', regex: '(?P<subject>.+)__(?P<datetime>.+)'}
  acquisition:
    template: '{subject}__{datetime}__{acq_type}'
    regex: '(?P<subject>.+)__(?P<datetime>.+)__(?P<acq_type>.+)'
"""


def test_check_subjects_uses_the_namespace_given_or_named(
    tree: Path, tmp_path: Path, capsys, caplog
) -> None:
    data = tmp_path / "data"
    (data / "s001").mkdir(parents=True)
    spec = tmp_path / "minimal.yaml"
    spec.write_text(MINIMAL, encoding="utf-8")
    # the tree's machine names msw: s001 builds s001_m0001_007, not s001
    assert _check_subjects(tree, "--data", str(data)) == 0
    out = capsys.readouterr().out
    assert "namespace: msw@4.4 (builtin:msw" in out
    assert "data: 0 match, 0 mismatch, 1 not in the tree" in out
    # the minimal namespace builds the key: a match
    assert _check_subjects(tree, "--data", str(data), "--namespace", str(spec)) == 0
    assert "data: 1 match, 0 mismatch" in capsys.readouterr().out
    # a tree naming two namespaces needs --namespace
    (tree / "namespaces").mkdir()
    (tree / "namespaces" / "minimal.yaml").write_text(MINIMAL, encoding="utf-8")
    setup = tree / "setups" / "setup-a.yaml"
    setup.write_text(
        setup.read_text().replace(
            "machine: rig-a",
            "machine: rig-a\n    namespace: ../namespaces/minimal.yaml",
        ),
        encoding="utf-8",
    )
    message = _refused(
        ["config", "check-subjects", "-cd", str(tree), "--data", str(data)], caplog
    )
    assert "the tree names several namespaces" in message
    assert message.endswith("pass --namespace")


@pytest.mark.parametrize(
    "argv",
    [
        ["subject", "list"],
        ["subject", "show", "-s", "s001"],
        ["subject", "set-state", "-s", "s001", "-t", "task-a", "curriculum.x=1"],
    ],
    ids=lambda argv: argv[1],
)
def test_subject_commands_refuse_several_namespaces_without_one_given(
    tree: Path, tmp_path: Path, caplog, capsys, argv: list[str]
) -> None:
    (tree / "namespaces").mkdir()
    (tree / "namespaces" / "minimal.yaml").write_text(MINIMAL, encoding="utf-8")
    setup = tree / "setups" / "setup-a.yaml"
    setup.write_text(
        setup.read_text().replace(
            "machine: rig-a",
            "machine: rig-a\n    namespace: ../namespaces/minimal.yaml",
        ),
        encoding="utf-8",
    )
    before = _snapshot(tree)
    message = _refused([*argv, "-cd", str(tree)], caplog)
    assert message.startswith("msw subject refused: the tree names several namespaces")
    assert message.endswith("pass --namespace")
    assert _snapshot(tree) == before
    if argv[1] != "set-state":
        spec = tree / "namespaces" / "minimal.yaml"
        run_cli([*argv, "--namespace", str(spec), "-cd", str(tree)])
        assert "s001" in capsys.readouterr().out


def test_subject_commands_take_a_namespace(tree: Path, tmp_path: Path, capsys) -> None:
    spec = tmp_path / "minimal.yaml"
    spec.write_text(MINIMAL, encoding="utf-8")
    run_cli(
        ["subject", "new", "-s", "mouse-1", "--namespace", str(spec), "-cd", str(tree)]
    )
    assert "(folder mouse-1)" in capsys.readouterr().out
    run_cli(
        ["subject", "show", "-s", "s001", "--namespace", str(spec), "-cd", str(tree)]
    )
    assert "folder s001\n" in capsys.readouterr().out
