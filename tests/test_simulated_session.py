"""A simulated `msw run` writes a session that msw-io reads, checks and audits clean.

The run is a real `msw run --simulate` in a child process, with a minimal task placed
on the ``murineshiftwork`` namespace path and a throwaway HOME, so the session folders,
file names and settings are the ones a rig writes. It guards the session layout and the
namespace tokens across changes to the run and config code.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

validate = pytest.importorskip("murineshiftwork.readers.validate")
migrate = pytest.importorskip("murineshiftwork.namespace.migrate")
session = pytest.importorskip("murineshiftwork.readers.session")

TASK = "_test_e2e_session"

TASK_PY = textwrap.dedent(
    """
    import time

    from murineshiftwork.logic.task_process import TaskProcess, TaskRunner
    from pybpodapi.protocol import Bpod, StateMachine


    class Task(TaskRunner):
        def run(self):
            for _ in range(3):
                if not self.continue_task:
                    break
                sma = StateMachine(bpod=self.bpod)
                sma.add_state(
                    state_name="wait",
                    state_timer=0.05,
                    state_change_conditions={Bpod.Events.Tup: "exit"},
                    output_actions=[],
                )
                self.bpod.send_state_machine(sma)
                if not self.bpod.run_state_machine(sma):
                    break


    def run_task(**kwargs):
        with TaskProcess(**kwargs) as tp:
            while tp.is_running():
                time.sleep(0.2)
    """
)


HOST = "schema_version: 3\nmachine: bench\n"

# a schema 3 tree of one machine, setup and subject; the alias table knows the task (it has no
# settings of its own) and the one framework key its task.yaml sets
TREE = {
    "machines/bench.yaml": """\
        schema_version: 3
        machines:
          bench:
            namespace: msw
            os: linux
            devices:
              bpod: {type: bpod, port: COM3}
        """,
    "setups/rig.yaml": """\
        schema_version: 3
        setups:
          rig:
            machine: bench
            uses: {bpod: bpod}
        """,
    "subjects/_test_subject.yaml": """\
        schema_version: 3
        subjects:
          _test_subject: {}
        """,
    ".msw/aliases.yaml": f"""\
        alias_version: 1
        common:
          record_video: {{status: renamed, to: settings.cameras.record.video}}
        tasks:
          {TASK}:
            keys: {{}}
        """,
}


def _tree(root: Path) -> Path:
    for name, text in TREE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def _package(tmp: Path) -> None:
    task_dir = tmp / "pkg" / "murineshiftwork" / "tasks" / TASK
    task_dir.mkdir(parents=True)
    (task_dir / "task.py").write_text(TASK_PY)
    (task_dir / "task.yaml").write_text(
        "session_type: e2e\nversion: 1\ndefault:\n  record_video: false\n"
    )
    (tmp / "home").mkdir()
    (tmp / "host.yaml").write_text(HOST, encoding="utf-8")


def _msw(tmp: Path, *args: str) -> subprocess.CompletedProcess:
    """``msw <args>`` in a child process, with the test task and a throwaway HOME."""
    env = {
        **os.environ,
        "HOME": str(tmp / "home"),
        "USERPROFILE": str(tmp / "home"),
        "MSW_MACHINE_CONFIG": str(tmp / "host.yaml"),
        "PYTHONPATH": os.pathsep.join(
            [str(tmp / "pkg"), *filter(None, [os.environ.get("PYTHONPATH")])]
        ),
    }
    env.pop("MSW_SIMULATE", None)
    cmd = [
        sys.executable,
        "-c",
        "import sys; from murineshiftwork.cli import run_cli; sys.exit(run_cli())",
        *args,
    ]
    return subprocess.run(
        cmd, env=env, capture_output=True, text=True, timeout=180, check=False
    )


def _run(tmp: Path, data: Path, subject: str, *config: str) -> None:
    proc = _msw(
        tmp, "run", "--simulate", "-t", TASK, "-s", subject, "--setup", "rig",
        *config, "-o", str(data),
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]


@pytest.fixture(scope="module")
def data_root(tmp_path_factory) -> Path:
    tmp = tmp_path_factory.mktemp("simulated_session")
    _package(tmp)
    data = tmp / "data"
    tree = _tree(tmp / "tree")
    _run(tmp, data, "_test_subject", "-cd", str(tree))
    return data


def _acquisition(data_root: Path) -> Path:
    (acq,) = [p for p in data_root.rglob("*__msw") if p.is_dir()]
    return acq


def test_session_layout(data_root):
    acq = _acquisition(data_root)
    container = acq.parent
    assert container.parent.name == "_test_subject"
    assert (container / "session_manifest.yaml").is_file()
    assert (acq / "acquisition_manifest.yaml").is_file()
    assert (acq / f"{acq.name}.msw.session.yaml").is_file()


def test_session_reads_and_checks_clean(data_root):
    acq = _acquisition(data_root)
    data = session.read_session_data(acq)
    assert data["is_complete_session"]
    assert data["settings.task"] is not None
    result = validate.validate_session(acq, verbose=False)
    assert result.passed, result.issues
    assert not result.warnings


def test_namespace_audit_flags_nothing(data_root):
    rc, report = migrate.audit(data_root)
    assert rc == 0
    assert not report["flagged"], report["flags"]
    assert report["counts"]["unparsed"] == 0
    assert report["counts"]["acq_type"] == {"msw": 1}


def test_run_json_records_the_prechecks(data_root):
    import json

    acq = _acquisition(data_root)
    (run_json,) = acq.glob("*.msw.run.json")
    prechecks = json.loads(run_json.read_text())["prechecks"]
    assert prechecks["simulated"] is True and prechecks["ok"] is True
    rows = {r["device"]: r for r in prechecks["checks"]}
    assert rows["bpod (bpod)"]["result"] == "simulated"
    assert rows["data dir"]["result"] == "ok"


# --- a namespace with no subject fields, named by an -f file or carried by a bundle

MINIMAL = """\
name: minimal
version: '1.0'
hierarchy: [subject, session, acquisition, file]
levels:
  subject: {template: '{subject}', regex: '(?P<subject>[\\w\\-]+)'}
  session:
    template: '{subject}__{datetime}'
    regex: '(?P<subject>.+?)__(?P<datetime>[0-9_]+)'
  acquisition:
    template: '{subject}__{datetime}__{acq_type}'
    optional_fields: [task]
    regex: '(?P<subject>.+?)__(?P<datetime>[0-9_]+)__(?P<acq_type>[a-z_]+)'
  file:
    template: '{acquisition}.{ext}'
    regex: '(?P<acquisition>.+)\\.(?P<ext>.+)'
"""

MOUSE = "subjects/mouse.yaml"


@pytest.fixture(scope="module")
def minimal_runs(tmp_path_factory) -> dict[str, Path]:
    """Two simulated runs of subject ``mouse-1`` (no subject id of the built-in
    namespace): one whose -f file names the minimal namespace for the setup, one
    from a bundle of a tree whose setup names it."""
    tmp = tmp_path_factory.mktemp("minimal_namespace")
    _package(tmp)
    tree = _tree(tmp / "tree")
    (tree / MOUSE).write_text(
        "schema_version: 3\nsubjects:\n  mouse-1: {}\n", encoding="utf-8"
    )
    extra = tmp / "f" / "ns.yaml"
    extra.parent.mkdir()
    extra.write_text(
        "schema_version: 3\nsetups:\n  rig: {namespace: minimal.yaml}\n",
        encoding="utf-8",
    )
    (extra.parent / "minimal.yaml").write_text(MINIMAL, encoding="utf-8")
    runs = {"f": tmp / "data-f", "bundle": tmp / "data-bundle"}
    _run(tmp, runs["f"], "mouse-1", "-cd", str(tree), "-f", str(extra))

    named = _tree(tmp / "named")
    (named / MOUSE).write_text((tree / MOUSE).read_text(), encoding="utf-8")
    (named / "namespaces").mkdir()
    (named / "namespaces" / "minimal.yaml").write_text(MINIMAL, encoding="utf-8")
    setup = named / "setups" / "rig.yaml"
    setup.write_text(
        setup.read_text().replace(
            "machine: bench",
            "machine: bench\n    namespace: ../namespaces/minimal.yaml",
        ),
        encoding="utf-8",
    )
    bundle = tmp / "run.bundle.yaml"
    proc = _msw(
        tmp, "config", "bundle", "-cd", str(named), "--setup", "rig", "-s",
        "mouse-1", "-t", TASK, "-o", str(bundle),
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    _run(tmp, runs["bundle"], "mouse-1", "-f", str(bundle))
    return runs


@pytest.mark.parametrize("how", ["f", "bundle"])
def test_a_minimal_namespace_names_the_folders_and_is_recorded(minimal_runs, how):
    import json

    import yaml

    data = minimal_runs[how]
    (acq,) = [p for p in data.rglob("*__msw") if p.is_dir()]
    assert acq.parent.parent.name == "mouse-1"  # the key is the folder name
    (session_yaml,) = acq.glob("*.msw.session.yaml")
    process = yaml.safe_load(session_yaml.read_text())["process"]
    assert (process["namespace"]["name"], process["namespace"]["version"]) == (
        "minimal",
        "1.0",
    )
    (run_json,) = acq.glob("*.msw.run.json")
    resolved = json.loads(run_json.read_text())["resolved"]["namespace"]
    assert resolved["name"] == "minimal"
    assert resolved["sha256"] == process["namespace"]["sha256"]


def test_a_run_naming_no_namespace_is_refused_in_one_line(tmp_path):
    _package(tmp_path)
    tree = _tree(tmp_path / "tree")
    machine = tree / "machines" / "bench.yaml"
    machine.write_text(
        machine.read_text().replace("    namespace: msw\n", ""), encoding="utf-8"
    )
    proc = _msw(
        tmp_path, "run", "--simulate", "-t", TASK, "-s", "_test_subject",
        "--setup", "rig", "-cd", str(tree), "-o", str(tmp_path / "data"),
    )  # fmt: skip
    assert proc.returncode != 0
    assert (
        "setup 'rig' and machine 'bench' name no namespace; set "
        "setups.rig.namespace or machines.bench.namespace (built-in: msw)"
    ) in proc.stderr + proc.stdout
    assert not (tmp_path / "data").exists()


def test_a_malformed_namespace_spec_is_refused_in_one_line(tmp_path):
    _package(tmp_path)
    tree = _tree(tmp_path / "tree")
    extra = tmp_path / "ns.yaml"
    extra.write_text(
        "schema_version: 3\nsetups:\n  rig: {namespace: bad.yaml}\n",
        encoding="utf-8",
    )
    (tmp_path / "bad.yaml").write_text("name: bad\nlevels: {}\n", encoding="utf-8")
    proc = _msw(
        tmp_path, "run", "--simulate", "-t", TASK, "-s", "_test_subject",
        "--setup", "rig", "-cd", str(tree), "-f", str(extra),
        "-o", str(tmp_path / "data"),
    )  # fmt: skip
    assert proc.returncode != 0
    out = proc.stderr + proc.stdout
    assert f"setups.rig.namespace: namespace {tmp_path / 'bad.yaml'}: no version" in out
