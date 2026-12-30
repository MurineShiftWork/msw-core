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


@pytest.fixture(scope="module")
def data_root(tmp_path_factory) -> Path:
    tmp = tmp_path_factory.mktemp("simulated_session")
    task_dir = tmp / "pkg" / "murineshiftwork" / "tasks" / TASK
    task_dir.mkdir(parents=True)
    (task_dir / "task.py").write_text(TASK_PY)
    (task_dir / "task.yaml").write_text(
        "session_type: e2e\nversion: 1\ndefault:\n  record_video: false\n"
    )
    (tmp / "home").mkdir()
    data = tmp / "data"
    tree = _tree(tmp / "tree")
    (tmp / "host.yaml").write_text(HOST, encoding="utf-8")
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
        "run",
        "--simulate",
        "-t",
        TASK,
        "-s",
        "_test_subject",
        "--setup",
        "rig",
        "-cd",
        str(tree),
        "-o",
        str(data),
    ]
    proc = subprocess.run(
        cmd, env=env, capture_output=True, text=True, timeout=180, check=False
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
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
