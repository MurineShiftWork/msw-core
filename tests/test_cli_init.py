"""msw init: the schema 3 host file from flags, validated, never inside a config tree,
never with a secret's value."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.host")

from murineshiftwork.config.host import load_host_file  # noqa: E402

from murineshiftwork.cli import run_cli  # noqa: E402


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    return home


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "machines").mkdir(parents=True)
    (root / "setups").mkdir()
    (root / "machines" / "rig-a.yaml").write_text(
        "schema_version: 3\nmachines:\n  rig-a: {}\n", encoding="utf-8"
    )
    return root


def _refused(argv: list[str], caplog) -> str:
    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as info:
        run_cli(argv)
    assert info.value.code == 1
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "\n" not in record.getMessage()
    return record.getMessage()


def test_init_writes_a_host_file_a_run_reads(home: Path, tree: Path, capsys) -> None:
    run_cli(
        [
            "init", "--machine", "rig-a", "-cd", str(tree), "--data", "/data/msw",
            "--path", "bonsai_exe=/opt/bonsai", "--service", "openephys.url=oe.example:1",
            "--camera-agent", "agent-a=http://agent-a.example/api/v1",
            "--secret", "camera_agents.token=agent_token", "--state-write", "tree",
        ]
    )  # fmt: skip
    path = home / ".msw-machine.yaml"
    out = capsys.readouterr().out
    assert f"wrote {path}" in out and f"machine 'rig-a' found in {tree}" in out
    host = load_host_file(path)
    assert host.machine == "rig-a"
    assert host.paths == {
        "config": str(tree),
        "data": "/data/msw",
        "bonsai_exe": "/opt/bonsai",
    }
    assert host.services["camera_agents"] == {
        "agent-a": {"url": "http://agent-a.example/api/v1"},
        "token": {"secret": "agent_token"},
    }
    assert host.services["openephys"] == {"url": "oe.example:1"}
    assert host.policy.state_write == "tree"
    text = path.read_text()
    assert "#   agent_token: {file: ~/.msw-secrets/agent_token}" in text
    assert "secrets" not in yaml.safe_load(text.split("---\n", 1)[1])


def test_a_machine_the_tree_lacks_is_named(home: Path, tree: Path, capsys) -> None:
    run_cli(["init", "--machine", "rig-b", "-cd", str(tree)])
    assert "warning: machine 'rig-b' is not in" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--service", "labwatch.token=abc"], "a secret's value is never written"),
        (["--service", "labwatch=abc"], "SERVICE.KEY=VALUE expected"),
        (["--camera-agent", "token=x"], "the agents' token is --secret"),
        (["--secret", "labwatch.token"], "KEY=VALUE expected"),
        (["--secret", "labwatch.token=Bad-Name"], "Bad-Name"),
    ],
)
def test_init_refuses_secrets_and_bad_flags(home: Path, caplog, extra, message) -> None:
    assert message in _refused(["init", "--machine", "rig-a", *extra], caplog)
    assert not (home / ".msw-machine.yaml").exists()


def test_init_never_writes_inside_a_tree(home: Path, tree: Path, caplog) -> None:
    out = tree / "host" / "rig-a.yaml"
    message = _refused(["init", "--machine", "rig-a", "-o", str(out)], caplog)
    assert f"is inside the config tree {tree}" in message
    assert not out.exists()


def test_init_keeps_an_existing_file_without_force(home: Path, caplog) -> None:
    path = home / ".msw-machine.yaml"
    path.write_text("schema_version: 3\nmachine: rig-z\n", encoding="utf-8")
    assert _refused(["init", "--machine", "rig-a"], caplog).endswith(
        "--force replaces it"
    )
    run_cli(["init", "--machine", "rig-a", "--force"])
    assert load_host_file(path).machine == "rig-a"


def test_init_needs_a_machine_without_a_terminal(home: Path, caplog) -> None:
    assert _refused(["init"], caplog).endswith("--machine NAME")


def test_init_asks_on_a_terminal(home: Path, monkeypatch, capsys) -> None:
    answers = iter(["rig-a", "", "/data/msw"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    run_cli(["init"])
    host = load_host_file(home / ".msw-machine.yaml")
    assert (host.machine, host.paths) == ("rig-a", {"data": "/data/msw"})
