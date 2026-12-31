"""A run from a bundle hands its camera backend the ensemble config the bundle
carries, not a path read again from disk."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("murineshiftwork.config.layered")
pytest.importorskip("msw_rce.config")  # the rce claim inlines the group's config file

from murineshiftwork.cli import run_cli  # noqa: E402

ENSEMBLE = """\
settings:
  max_recording_duration_sec: 60.0
agents:
  cam-a:
    camera_config:
      description: top
"""

FILES = {
    "machines/rig-a.yaml": """\
schema_version: 3
machines:
  rig-a:
    namespace: msw
    devices:
      bpod: {type: bpod, port: COM1}
      cams:
        type: cameras
        groups:
        - name: rce
          backend: rce
          record: with_video
          settings:
            config: ../device_configs/cameras/rig-a.cameras.yaml
          units: []
""",
    "setups/setup-a.yaml": """\
schema_version: 3
setups:
  setup-a:
    machine: rig-a
    uses: {bpod: bpod, cameras: cams}
""",
    "subjects/s001.yaml": """\
schema_version: 3
subjects:
  s001:
    identity: {animal_id: m0001}
""",
    "tasks/task-a.yaml": """\
schema_version: 3
tasks:
  task-a:
    settings:
      window: 1
""",
    "device_configs/cameras/rig-a.cameras.yaml": ENSEMBLE,
    ".msw/aliases.yaml": """\
alias_version: 1
common: {}
tasks:
  task-a:
    moved: [window]
""",
}


class StubBackend:
    """Records what ``configure`` is given."""

    configured: list = []
    acq_type, version = "video_rce", "1.0"

    def configure(self, settings, units):
        type(self).configured.append(dict(settings))

    def preflight(self):
        return []

    def close(self):
        pass


def test_a_bundle_run_hands_the_backend_the_inlined_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from murineshiftwork.config.host import load_host_file

    from murineshiftwork.cli.evaluate import _resolve_camera_groups
    from murineshiftwork.hardware.camera.session import CameraSession
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    tree = tmp_path / "tree"
    for rel, text in FILES.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "home" / "none.yaml"))
    monkeypatch.delenv("MSW_CONFIG_DIR", raising=False)
    bundle = tmp_path / "run.bundle.yaml"
    run_cli(
        ["config", "bundle", "-cd", str(tree), "--setup", "setup-a", "-t", "task-a",
         "-s", "s001", "-o", str(bundle)]
    )  # fmt: skip
    # the run has no tree, and a working dir holding another file of that name
    other = tmp_path / "elsewhere"
    (other / "device_configs" / "cameras").mkdir(parents=True)
    (other / "device_configs" / "cameras" / "rig-a.cameras.yaml").write_text(
        "agents: {}\n", encoding="utf-8"
    )
    monkeypatch.chdir(other)
    host = tmp_path / "host.yaml"
    host.write_text(
        "schema_version: 3\nmachine: rig-a\nservices:\n  camera_agents:\n"
        "    cam-a: {url: 'http://cam-a.example'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host))

    config = V3Config.from_source(config_source("", [str(bundle)]))
    prepared = config.prepare(
        "setup-a", "s001", "task-a", host=load_host_file(host), simulate=True
    )
    args = {
        "config_dir": "",
        "config_file_camera": "",
        "out_path": str(tmp_path / "data"),
    }
    _resolve_camera_groups(args, prepared.setup)
    assert len(args["camera_groups"]) == 1
    assert args["config_file_camera"] == ""

    StubBackend.configured = []
    session = CameraSession(
        args["camera_groups"], backend_loader=lambda _: StubBackend()
    )
    session.preflight()
    (settings,) = StubBackend.configured
    assert settings["config"]["file"].endswith("rig-a.cameras.yaml")
    assert settings["config"]["content"]["agents"]["cam-a"]["camera_config"] == {
        "description": "top"
    }
    assert settings["data_dir"] == str(tmp_path / "data")
    assert settings["agents"] == {"cam-a": {"url": "http://cam-a.example"}}


def test_the_camera_file_check_accepts_an_inlined_config() -> None:
    from murineshiftwork.cli.preflight import camera_group_file_error
    from murineshiftwork.hardware.camera.selection import camera_names
    from murineshiftwork.logic.config.models import CameraGroup

    inlined = {
        "file": "cams.yaml",
        "content": {"agents": {"a": {"camera_config": {"description": "top"}}}},
    }
    group = CameraGroup(name="rce", backend="rce", settings={"config": inlined})
    assert camera_group_file_error(group) == ""
    assert camera_names(group) == ["top"]
