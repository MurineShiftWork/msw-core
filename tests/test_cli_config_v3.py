"""msw config validate, show and where on a small schema 3 tree, read as msw run
reads it; and the retired v2 config commands."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.layered")

from murineshiftwork.cli import run_cli  # noqa: E402
from murineshiftwork.cli.config_v3 import run_key, validate, where  # noqa: E402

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
    settings:
      barcode: {bit_duration_s: 0.05}
""",
    "subjects/s001.yaml": """\
schema_version: 3
subjects:
  s001:
    identity: {animal_id: m0001}
tasks:
  task-a:
    settings:
      reward: 3
""",
    "tasks/task-a.yaml": """\
schema_version: 3
tasks:
  task-a:
    settings:
      reward: 2
      window: 1
    modes:
      probe:
        window: 5
""",
    ".msw/aliases.yaml": """\
alias_version: 1
common: {}
tasks:
  task-a:
    keys:
      reward_ul: {status: renamed, to: settings.tasks.task-a.reward}
    moved: [window]
""",
}


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tree"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    # no host file and no v2 machine config reach the tests
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "home" / "none.yaml"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    return root


def _exit(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as info:
        run_cli(argv)
    return int(info.value.code or 0)


def test_a_clean_tree_validates(tree: Path, capsys) -> None:
    run_cli(["config", "validate", "-cd", str(tree), "-t", "task-a", "--mode", "probe"])
    out = capsys.readouterr().out
    assert out.strip().endswith("checked 2 setup(s)/run(s): no problems")


def test_every_broken_file_is_reported_with_its_line(tree: Path, capsys) -> None:
    (tree / "setups" / "setup-b.yaml").write_text(
        "schema_version: 3\nsetups:\n  setup-b: [\n", encoding="utf-8"
    )
    (tree / "subjects" / "s002.yaml").write_text(
        "schema_version: 2\nsubjects: {}\n", encoding="utf-8"
    )
    assert _exit(["config", "validate", "-cd", str(tree)]) == 1
    out = capsys.readouterr().out
    assert "error: setups/setup-b.yaml:4: while parsing a flow node expected" in out
    assert "subjects/s002.yaml: schema_version is 2" in out
    assert out.strip().endswith("2 problem(s)")


def test_a_file_of_a_newer_schema_minor_is_refused_in_one_line(
    tree: Path, capsys
) -> None:
    path = tree / "setups" / "setup-a.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "schema_version: 3", 'schema_version: "3.1"', 1
        ),
        encoding="utf-8",
    )
    line = (
        "setups/setup-a.yaml: schema 3.1 needs a newer msw (this one reads up to "
        "3.0); upgrade msw"
    )
    assert _exit(["config", "validate", "-cd", str(tree)]) == 1
    assert f"error: {line}" in capsys.readouterr().out.splitlines()
    assert _exit(["config", "show", "-cd", str(tree), "--setup", "setup-a"]) != 0


def test_document_problems_name_the_file(tree: Path) -> None:
    (tree / "setups" / "setup-b.yaml").write_text(
        "schema_version: 3\nsetups:\n  setup-b: {machine: rig-z}\n", encoding="utf-8"
    )
    found = validate(str(tree))
    assert found.problems and "setup-b" in " ".join(found.problems)


def test_a_run_setting_the_task_would_not_see_is_a_problem(tree: Path) -> None:
    path = tree / "subjects" / "s001.yaml"
    path.write_text(path.read_text() + "      rewrad: 4\n", encoding="utf-8")
    assert validate(str(tree)).problems == []  # only a run of the task sees it
    found = validate(str(tree), task="task-a")
    (problem,) = found.problems
    assert problem.startswith("setup-a/s001/task-a: ")
    assert "settings.tasks.task-a.rewrad (subjects/s001.yaml:9)" in problem


def test_names_given_must_exist(tree: Path) -> None:
    found = validate(str(tree), setup="setup-z", subject="s009", task="task-z")
    assert found.problems == [
        "no setup 'setup-z' in the config",
        "no subject 's009' in the config",
        "no task 'task-z' in the alias table",
    ]


def test_a_subject_without_a_task_is_refused_in_one_line(tree: Path, caplog) -> None:
    with caplog.at_level(logging.ERROR):
        assert _exit(["config", "validate", "-cd", str(tree), "-s", "s001"]) == 1
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage().endswith("give -t TASK too")


def test_show_names_the_level_file_and_line_of_each_value(tree: Path, capsys) -> None:
    run_cli(
        [
            "config", "show", "-cd", str(tree), "--setup", "setup-a", "-t", "task-a",
            "-s", "s001", "--mode", "probe", "-ts", "barcode.bit_duration_s=0.04",
            "--json",
        ]
    )  # fmt: skip
    shown = json.loads(capsys.readouterr().out)
    assert shown["config_schema"] == "3.0"
    values = {v["key"]: v for v in shown["values"]}
    reward = values["settings.tasks.task-a.reward"]
    assert (reward["value"], reward["level"]) == (3, "subject")
    assert (reward["file"], reward["line"]) == ("subjects/s001.yaml", 8)
    window = values["settings.tasks.task-a.window"]
    assert (window["value"], window["level"]) == (5, "mode")
    barcode = values["settings.barcode.bit_duration_s"]
    assert (barcode["value"], barcode["level"]) == (0.04, "run")
    assert "run_id" not in values


def test_show_refuses_the_ts_keys_a_run_refuses(tree: Path, caplog) -> None:
    argv = ["config", "show", "-cd", str(tree), "--setup", "setup-a", "-t", "task-a"]
    with caplog.at_level(logging.ERROR):
        assert _exit([*argv, "-s", "s001", "-ts", "rewrad=4"]) == 1
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "settings.tasks.task-a.rewrad (cli:--set)" in record.getMessage()
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        assert _exit([*argv, "-s", "s001", "-ts", "barcode.nonexistent=1"]) == 1
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "barcode.nonexistent: not a settings key" in record.getMessage()


def test_show_without_a_task_is_the_setups_check_run(tree: Path, capsys) -> None:
    run_cli(["config", "show", "-cd", str(tree), "--setup", "setup-a", "--key", "uses"])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "setup setup-a: check run (machine and setup levels)"
    assert out[1] == "config schema 3.0"
    assert any(
        line.startswith("uses.bpod") and "setups/setup-a.yaml:5" in line for line in out
    )


def test_where_lists_every_level_writing_a_key(tree: Path) -> None:
    found = {(w, level) for w, level, _, _ in where("window", str(tree))}
    assert found == {
        ("tasks/task-a.yaml:6", "task"),
        ("tasks/task-a.yaml:9", "mode probe"),
    }
    levels = [level for _, level, _, _ in where("reward", str(tree))]
    assert levels == ["task", "subject s001"]  # in load order


def test_where_says_when_a_later_file_replaced_a_value(
    tree: Path, tmp_path: Path
) -> None:
    extra = tmp_path / "run.yaml"
    extra.write_text(
        "schema_version: 3\ntasks:\n  task-a:\n    settings:\n      window: 9\n",
        encoding="utf-8",
    )
    found = where("tasks.task-a.settings.window", str(tree), [str(extra)])
    assert [(w.split(":")[0], level, v) for w, level, _, v in found] == [
        ("tasks/task-a.yaml", "task", "<replaced by cli:-f[0]:run.yaml>"),
        ("tasks/task-a.yaml", "mode probe", 5),
        ("cli", "task", 9),
    ]


def test_where_exits_1_when_nothing_writes_the_key(tree: Path, capsys) -> None:
    assert _exit(["config", "where", "nothing.here", "-cd", str(tree)]) == 1
    assert "no file or package default writes it" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (("tasks", "t", "settings", "a"), ("settings.tasks.t.a", "task")),
        (("tasks", "t", "modes", "m", "a"), ("settings.tasks.t.a", "mode m")),
        (
            ("procedures", "p", "presets", "q", "v"),
            ("settings.procedures.p.v", "preset q"),
        ),
        (("setups", "S", "settings", "barcode"), ("settings.barcode", "setup S")),
        (
            ("subjects", "s", "tasks", "t", "settings", "a"),
            ("settings.tasks.t.a", "subject s"),
        ),
        (("subjects", "s", "state", "tasks", "t"), ("state.tasks.t", "state s")),
        (("machines", "m", "devices", "bpod"), None),
    ],
)
def test_run_key_names_a_file_path_as_a_run_names_it(path, expected) -> None:
    assert run_key(path) == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["config", "upgrade", "--all", "--yes"],
        ["config", "migrate-subjects", "--dry-run"],
        ["configs", "archive", "subjects/x.yaml"],
    ],
)
def test_retired_commands_point_to_migrate(argv, capsys) -> None:
    assert _exit(argv) == 1
    err = capsys.readouterr().err.strip()
    assert err.count("\n") == 0
    name = " ".join(argv[:2]) if argv[0] == "config" else "configs"
    assert err.startswith(f"msw {name}: ") and "msw config migrate" in err


def _bundle(tree: Path, tmp_path: Path) -> Path:
    out = tmp_path / "run.bundle.yaml"
    run_cli(
        ["config", "bundle", "-cd", str(tree), "--setup", "setup-a", "-t", "task-a",
         "-s", "s001", "-o", str(out)]
    )  # fmt: skip
    return out


def test_a_bundle_resolves_as_the_tree_does(tree: Path, tmp_path: Path, capsys) -> None:
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    out = _bundle(tree, tmp_path)
    assert capsys.readouterr().out.startswith(
        f"wrote {out}: 4 fragment, the alias table"
    )
    combo = {
        "setup": "setup-a",
        "subject": "s001",
        "task": "task-a",
        "mode": None,
    }
    from_tree = V3Config.from_source(config_source(str(tree))).bridge.resolution(combo)
    source = config_source("", [str(out)])
    assert (source.root, source.bundle) == (None, out)
    entries = yaml.safe_load(out.read_text(encoding="utf-8"))["entries"]
    assert {e.get("schema_version") for e in entries if e["kind"] != "reference"} == {
        "3.0"
    }
    from_bundle = V3Config.from_source(source).bridge.resolution(combo)
    assert from_bundle.run.payload_sha256 == from_tree.run.payload_sha256
    assert from_bundle.run.source.kind == "bundle"
    assert from_bundle.provenance == from_tree.provenance


def test_a_bundle_is_the_whole_config(tree: Path, tmp_path: Path) -> None:
    from murineshiftwork.logic.config_source import ConfigSourceError, config_source

    out = _bundle(tree, tmp_path)
    with pytest.raises(ConfigSourceError, match="a bundle is the run's whole config"):
        config_source(str(tree), [str(out)])


def test_an_edited_bundle_is_refused(tree: Path, tmp_path: Path) -> None:
    from murineshiftwork.config import ConfigError

    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import RunV3Error, V3Config

    out = _bundle(tree, tmp_path)
    text = out.read_text(encoding="utf-8")
    out.write_text(text.replace("reward: 3", "reward: 9"), encoding="utf-8")
    with pytest.raises(ConfigError, match="does not match its sha256"):
        V3Config.from_source(config_source("", [str(out)]))
    out.write_text(
        text.replace("bundle_version: 1", "bundle_version: 2"), encoding="utf-8"
    )
    with pytest.raises(RunV3Error, match="bundle_version 2"):
        V3Config.from_source(config_source("", [str(out)]))


def test_a_bundle_keeps_windows_line_ends(tree: Path, tmp_path: Path) -> None:
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    for path in tree.rglob("*.yaml"):
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    out = _bundle(tree, tmp_path)
    combo = {
        "setup": "setup-a",
        "subject": "s001",
        "task": "task-a",
        "mode": None,
    }
    from_tree = V3Config.from_source(config_source(str(tree)))
    from_bundle = V3Config.from_source(config_source("", [str(out)]))
    assert (
        from_bundle.bridge.loaded.hashes.items()
        <= from_tree.bridge.loaded.hashes.items()
    )
    assert (
        from_bundle.bridge.resolution(combo).run.payload_sha256
        == from_tree.bridge.resolution(combo).run.payload_sha256
    )


def test_show_names_the_namespace_and_where(tree: Path, capsys) -> None:
    run_cli(["config", "show", "-cd", str(tree), "--setup", "setup-a"])
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("namespace "))
    assert line.startswith("namespace msw@4.4: 'msw' [machine machines/rig-a.yaml:")
    assert "builtin:msw, sha256 " in line


@pytest.mark.parametrize(
    ("subject", "mode", "wrong"),
    [
        ("s001", "probe", "mode 'probe' (bundle: None)"),
        ("", None, "subject None (bundle: 's001')"),
        ("s002", None, "subject 's002' (bundle: 's001')"),
    ],
)
def test_a_bundle_runs_only_the_run_it_was_made_for(
    tree: Path, tmp_path: Path, subject: str, mode: str | None, wrong: str
) -> None:
    from murineshiftwork.config.host import load_host_file

    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import RunV3Error, V3Config

    out = _bundle(tree, tmp_path)
    host = tmp_path / "host.yaml"
    host.write_text("schema_version: 3\nmachine: rig-a\n", encoding="utf-8")
    config = V3Config.from_source(config_source("", [str(out)]))
    with pytest.raises(RunV3Error) as info:
        config.prepare(
            "setup-a", subject, "task-a", mode, host=load_host_file(host), simulate=True
        )
    assert str(info.value) == (
        f"the bundle was made for another run: {wrong}; make a bundle for this run "
        "(msw config bundle)"
    )


def test_a_bundle_names_each_part_that_differs() -> None:
    from murineshiftwork.logic.bundle import BundleError, check_run

    made = {"setup": "setup-a", "task": "task-a", "subject": "s001"}
    check_run(made, {**made, "mode": None})
    with pytest.raises(BundleError, match="setup 'setup-b' .*task 'task-b'"):
        check_run(made, {**made, "setup": "setup-b", "task": "task-b"})


def test_a_bundle_is_written_into_a_new_folder(tree: Path, tmp_path: Path) -> None:
    out = tmp_path / "new" / "deeper" / "run.bundle.yaml"
    run_cli(
        ["config", "bundle", "-cd", str(tree), "--setup", "setup-a", "-t", "task-a",
         "-s", "s001", "-o", str(out)]
    )  # fmt: skip
    assert out.is_file()


def test_a_bundle_that_cannot_be_written_is_refused_in_one_line(
    tree: Path, tmp_path: Path, caplog
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    out = blocker / "run.bundle.yaml"  # a folder where a file is
    with caplog.at_level(logging.ERROR):
        assert _exit(
            ["config", "bundle", "-cd", str(tree), "--setup", "setup-a", "-t",
             "task-a", "-s", "s001", "-o", str(out)]
        ) == 1  # fmt: skip
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.exc_info is None and "\n" not in record.getMessage()
    assert f"{out}: cannot write the bundle" in record.getMessage()


def test_a_bundle_run_bundles_again_with_its_namespace(
    tree: Path, tmp_path: Path
) -> None:
    out = _bundle(tree, tmp_path)
    again = tmp_path / "again.bundle.yaml"
    run_cli(
        ["config", "bundle", "-f", str(out), "--setup", "setup-a", "-t", "task-a",
         "-s", "s001", "-o", str(again)]
    )  # fmt: skip
    first = yaml.safe_load(out.read_text(encoding="utf-8"))
    second = yaml.safe_load(again.read_text(encoding="utf-8"))
    for part in ("run", "aliases", "namespace", "entries"):
        assert second[part] == first[part]
    assert second["source"]["kind"] == "bundle"


def test_the_alias_table_is_part_of_the_run_hash(tree: Path) -> None:
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    combo = {"setup": "setup-a", "subject": "s001", "task": "task-a", "mode": None}

    def payload() -> str:
        config = V3Config.from_source(config_source(str(tree)))
        return str(config.bridge.resolution(combo).run.payload_sha256)

    before = payload()
    aliases = tree / ".msw" / "aliases.yaml"
    aliases.write_text(
        aliases.read_text(encoding="utf-8") + "    reward_x: {status: dropped}\n",
        encoding="utf-8",
    )
    assert payload() != before
