"""Binding a resolved schema 3 run with a host file."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.host")

from msw_plugin_api.sections import ClaimSet, SectionClaim  # noqa: E402
from murineshiftwork.config import (  # noqa: E402
    ConfigError,
    RunRequest,
    load_config,
    resolve,
)
from murineshiftwork.config.claims import claim_set  # noqa: E402
from murineshiftwork.config.host import parse_host_file  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402

from murineshiftwork.logic.bind import (  # noqa: E402
    BindError,
    HostSetError,
    bind,
    parse_host_set,
    secret_host_kw,
)

NOW = datetime(2026, 6, 1, tzinfo=UTC)


class _Service(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str | None = None
    token: Any = None


CLAIMS = claim_set(
    ClaimSet.build([SectionClaim("services.lab", _Service, owner="", version="")])
)


def _calibration(measured_at: str = "2026-05-01T10:00:00+00:00") -> dict:
    return {
        "substance": "water",
        "measured_at": measured_at,
        "points": [
            {"open_s": 0.01, "volume_ul": 0.5},
            {"open_s": 0.05, "volume_ul": 2.0},
            {"open_s": 0.1, "volume_ul": 4.5},
        ],
        "fit": {"model": "exponential"},
        "provenance": {"source": "migrated"},
    }


def _machine(**extra: Any) -> dict:
    machine = {
        "os": "linux",
        "settings": {"calibration_policy": {"stale_days": 180}},
        "services": {"lab": {}},
        "devices": {
            "bpod": {"type": "bpod", "port": "ttyACM0"},
            "stage": {
                "type": "stage_tower",
                "port_by_path": "pci-test-usb-0:1:1.0",
                "axes": {
                    "x": {
                        "id": 1,
                        "position_min": 0,
                        "position_max": 10,
                        "velocity_max": 0,
                        "operating_mode": "OP_POSITION",
                    }
                },
            },
            "camera-config": {"type": "sound", "device": "${paths.sounds}/card"},
        },
        "boxes": {
            "box": {
                "ports": {1: {"reward": {"modality": "liquid", "substance": "water"}}},
                "valves": {1: {"calibration": _calibration()}},
            }
        },
    }
    machine.update(extra)
    return machine


def _tree(root: Path, machine: dict | None = None, setup: dict | None = None) -> Path:
    files = {
        "machines/rig.yaml": {"machines": {"rig": machine or _machine()}},
        "setups/s.yaml": {
            "setups": {
                "s": {
                    "machine": "rig",
                    "uses": {
                        "bpod": "bpod",
                        "box": "box",
                        "stage": "stage",
                        "sound": "camera-config",
                    },
                    **(setup or {}),
                }
            }
        },
        "subjects/s001.yaml": {
            "subjects": {"s001": {"identity": {"animal_id": "m0001"}}}
        },
    }
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump({"schema_version": 3, **data}, sort_keys=False),
            encoding="utf-8",
        )
    return root


def _run(root: Path, claims: Any = CLAIMS) -> Any:
    document = load_config(root, claims=claims).document
    return resolve(
        document,
        RunRequest.session("s", "s001", "t"),
        package_defaults={},
        known_tasks=["t"],
        claims=claims,
    ).run


def _host(**extra: Any) -> Any:
    return parse_host_file(
        {"schema_version": 3, "machine": "rig", "paths": {"sounds": "/snd"}, **extra}
    )


@pytest.fixture
def run(tmp_path: Path) -> Any:
    return _run(_tree(tmp_path / "tree"))


def test_bind_applies_the_host_and_derives_what_execution_needs(run: Any) -> None:
    bound = bind(
        run,
        _host(services={"lab": {"url": "lab-host"}}),
        simulate=True,
        claims=CLAIMS,
        now=NOW,
    )
    assert bound.ports["bpod"] == "/dev/ttyACM0"
    assert bound.ports["stage"] == "/dev/serial/by-path/pci-test-usb-0:1:1.0"
    assert any("does not exist (simulated run)" in w for w in bound.warnings)
    assert bound.devices["camera-config"]["device"] == "/snd/card"
    assert bound.services == {"lab": {"url": "lab-host"}}
    assert bound.stage is not None and bound.stage["axes"]["x"]["id"] == 1
    assert 0.01 < bound.valve_s_for_ul(1, 2.0) < 0.1
    with pytest.raises(ValueError, match="no calibration"):
        bound.valve_s_for_ul(3, 2.0)
    record = bound.to_record(NOW)
    assert record.model == "msw.bound_run"
    assert record.payload_sha256 == run.payload_sha256
    assert record.valves["1"]["stale"] is False
    assert record.host["warnings"] == list(bound.warnings)
    assert any("does not exist (simulated run)" in w for w in record.host["warnings"])


def test_a_run_for_another_machine_is_refused(run: Any) -> None:
    host = parse_host_file({"schema_version": 3, "machine": "other"})
    with pytest.raises(BindError, match="this host is 'other'"):
        bind(run, host, simulate=True, claims=CLAIMS)


def test_a_missing_device_link_refuses_a_real_run(run: Any) -> None:
    with pytest.raises(BindError, match="is the stage plugged in"):
        bind(run, _host(), claims=CLAIMS, now=NOW)


def test_port_by_path_on_a_windows_machine_is_refused(run: Any) -> None:
    # the loader refuses this too; a run from another source is checked again
    windows = run.model_copy(
        update={"machine": run.machine.model_copy(update={"os": "windows"})}
    )
    with pytest.raises(BindError, match="port_by_path on a Windows machine"):
        bind(windows, _host(), simulate=True, claims=CLAIMS)


@pytest.mark.parametrize("policy", ["refuse", "warn"])
def test_package_versions_follow_the_host_policy(run: Any, policy: str) -> None:
    other = run.model_copy(update={"packages": {**run.packages, "msw-io": "0.0.1"}})
    host = _host(policy={"package_mismatch": policy})
    if policy == "refuse":
        with pytest.raises(BindError, match="msw-io 0.0.1 resolved the run"):
            bind(other, host, simulate=True, claims=CLAIMS)
    else:
        bound = bind(other, host, simulate=True, claims=CLAIMS)
        assert any("(policy: warn)" in w for w in bound.warnings)


def test_other_claims_or_defaults_are_a_mismatch(run: Any) -> None:
    with pytest.raises(BindError, match="claims differ"):
        bind(
            run.model_copy(update={"claims_sha256": "0" * 64}),
            _host(),
            simulate=True,
            claims=CLAIMS,
        )
    with pytest.raises(BindError, match="defaults differ"):
        bind(
            run.model_copy(update={"defaults_sha256": "1" * 64}),
            _host(),
            simulate=True,
            claims=CLAIMS,
            defaults_sha256="2" * 64,
        )


def test_an_unclaimed_section_refuses_the_run(tmp_path: Path) -> None:
    bare = claim_set(ClaimSet())
    run = _run(_tree(tmp_path), claims=bare)
    with pytest.raises(BindError, match="services.lab: no installed package"):
        bind(run, _host(), simulate=True, claims=bare)


def test_a_host_service_the_machine_does_not_declare_is_left_out(run: Any) -> None:
    bound = bind(
        run, _host(services={"oe": {"url": "x"}}), simulate=True, claims=CLAIMS
    )
    assert "oe" not in bound.services
    assert any("services.oe: not used" in w for w in bound.warnings)


def test_an_undefined_path_refuses_the_run(run: Any) -> None:
    host = parse_host_file({"schema_version": 3, "machine": "rig"})
    with pytest.raises(BindError, match="undefined path variable 'paths.sounds'"):
        bind(run, host, simulate=True, claims=CLAIMS)


def test_secrets_are_filled_and_only_their_source_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_file = tmp_path / "host.yaml"
    host_file.write_text("schema_version: 3\nmachine: rig\n", encoding="utf-8")
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(host_file))
    monkeypatch.setenv("HOME", str(tmp_path))
    run = _run(_tree(tmp_path / "t"))
    host = _host(services={"lab": {"token": {"secret": "lab_token"}}})
    with pytest.raises(BindError, match="secret lab_token"):
        bind(run, host, simulate=True, claims=CLAIMS)
    monkeypatch.setenv("MSW_SECRET_LAB_TOKEN", "s3cret")
    bound = bind(run, host, simulate=True, claims=CLAIMS)
    assert bound.secret_filled("services")["lab"]["token"].reveal() == "s3cret"
    assert bound.secrets == {"lab_token": "env"}
    assert (
        "s3cret" not in repr(bound) and "s3cret" not in bound.to_record(NOW).to_json()
    )


@pytest.mark.skipif(
    not secret_host_kw(object()), reason="msw-plugin-api before 0.7.0a5 takes no host"
)
def test_secrets_resolve_against_the_host_bind_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # no default host file anywhere: only the passed host defines the secret
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RIG_A_AGENTS", "agent-s3cret")
    run = _run(_tree(tmp_path / "t"))
    host = _host(
        services={"lab": {"token": {"secret": "camera_agent_token"}}},
        secrets={"camera_agent_token": {"env": "RIG_A_AGENTS"}},
    )
    bound = bind(run, host, simulate=True, claims=CLAIMS)
    assert bound.secret_filled("services")["lab"]["token"].reveal() == "agent-s3cret"
    assert "agent-s3cret" not in bound.to_record(NOW).to_json()
    assert "camera_agent_token" in bound.secrets


def test_a_stale_calibration_warns(tmp_path: Path) -> None:
    machine = _machine()
    machine["boxes"]["box"]["valves"][1]["calibration"] = _calibration(
        "2025-01-01T10:00:00+00:00"
    )
    bound = bind(
        _run(_tree(tmp_path, machine)), _host(), simulate=True, claims=CLAIMS, now=NOW
    )
    assert bound.valves[1].stale
    assert any("valve 1: calibration is" in w for w in bound.warnings)


def test_a_stored_fit_is_used_and_an_edited_one_refused(tmp_path: Path) -> None:
    from murineshiftwork.logic.calibration.stored_fit import fit_record

    machine = _machine()
    cal = machine["boxes"]["box"]["valves"][1]["calibration"]
    pairs = [[p["open_s"], p["volume_ul"]] for p in cal["points"]]
    cal["fit"] = fit_record(pairs, "linear")
    bound = bind(
        _run(_tree(tmp_path / "a", machine)),
        _host(),
        simulate=True,
        claims=CLAIMS,
        now=NOW,
    )
    assert bound.valves[1].stored
    assert not any("no stored fit" in w for w in bound.warnings)
    cal["fit"]["coefficients"]["a"] += 1.0
    with pytest.raises(BindError, match="valve 1: the stored linear coefficients"):
        bind(
            _run(_tree(tmp_path / "b", machine)),
            _host(),
            simulate=True,
            claims=CLAIMS,
            now=NOW,
        )


def test_a_serial_device_without_a_port_is_refused(run: Any) -> None:
    from murineshiftwork.config.frozen import freeze, thaw

    devices = {
        name: {k: v for k, v in dev.items() if k not in ("port", "port_by_path")}
        for name, dev in thaw(run.devices).items()
    }
    with pytest.raises(BindError, match="has no port or port_by_path"):
        bind(
            run.model_copy(update={"devices": freeze(devices)}),
            _host(),
            simulate=True,
            claims=CLAIMS,
            now=NOW,
        )


def test_a_host_service_close_to_a_declared_one_names_it(run: Any) -> None:
    bound = bind(
        run, _host(services={"labb": {"url": "x"}}), simulate=True, claims=CLAIMS
    )
    assert any("did you mean 'lab'?" in w for w in bound.warnings)


def test_env_interpolation_in_the_config_is_refused(tmp_path: Path) -> None:
    machine = _machine()
    machine["devices"]["camera-config"]["device"] = "${env:MSW_SECRET_X}/card"
    with pytest.raises(BindError) as info:
        bind(_run(_tree(tmp_path, machine)), _host(), simulate=True, claims=CLAIMS)
    assert info.value.problems == [
        "devices.camera-config.device: ${env:...} is not taken in the config, only "
        "${paths.<name>}; a value that differs per host belongs in the host file's "
        "paths"
    ]


def test_env_interpolation_in_the_host_file_is_kept(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MSW_TEST_LAB_HOST", "lab-host")
    host = _host(
        paths={"sounds": "${env:MSW_TEST_LAB_HOST}/snd"},
        services={"lab": {"url": "https://${env:MSW_TEST_LAB_HOST}"}},
    )
    bound = bind(run, host, simulate=True, claims=CLAIMS)
    assert bound.services["lab"]["url"] == "https://lab-host"
    assert bound.devices["camera-config"]["device"] == "lab-host/snd/card"


@pytest.mark.parametrize(
    "block",
    [{"url": "https://elsewhere"}, {"token": {"secret": "db_password"}}],
)
def test_an_endpoint_or_secret_in_the_config_is_refused(
    tmp_path: Path, block: dict
) -> None:
    # the config loader refuses it first; bind refuses it for a loader that does not
    with pytest.raises(
        (BindError, ConfigError), match=r"services\.lab\.(url|token): .*the config"
    ):
        bind(
            _run(_tree(tmp_path, _machine(services={"lab": block}))),
            _host(),
            simulate=True,
            claims=CLAIMS,
        )


def test_host_set_merges_over_the_host_file_for_one_run(run: Any) -> None:
    host = _host(services={"lab": {"url": "https://lab-a"}})
    bound = bind(
        run,
        host,
        simulate=True,
        claims=CLAIMS,
        host_set=["paths.sounds=/other", "services.lab.url=https://lab-b"],
    )
    assert bound.services["lab"]["url"] == "https://lab-b"
    assert bound.devices["camera-config"]["device"] == "/other/card"
    assert host.paths == {"sounds": "/snd"}  # the host file is not changed
    record = bound.to_record(NOW)
    assert record.host["overrides"] == {
        "paths.sounds": "cli:--host-set",
        "services.lab.url": "cli:--host-set",
    }
    assert record.paths["sounds"] == "/other"
    assert (
        "overrides"
        not in bind(run, host, simulate=True, claims=CLAIMS).to_record(NOW).host
    )


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ("services.lab.token=abc", "secrets are never given on the command line"),
        ("services.lab.api_key=abc", "secrets are never given on the command line"),
        ("paths.sounds", "expected KEY=VALUE"),
        ("settings.x=1", "only paths.<name>, services.<service>.<key> and"),
        ("paths.sounds=", "empty value"),
        ("services.oe.url=x", "the machine declares no service 'oe'"),
    ],
)
def test_host_set_refuses(run: Any, item: str, message: str) -> None:
    with pytest.raises(BindError, match=re.escape(message)):
        bind(run, _host(), simulate=True, claims=CLAIMS, host_set=[item])


def test_host_set_does_not_replace_a_host_secret(run: Any) -> None:
    host = _host(services={"lab": {"auth": {"secret": "lab_token"}}})
    with pytest.raises(BindError, match="the host file names a secret there"):
        bind(run, host, simulate=True, claims=CLAIMS, host_set=["services.lab.auth=x"])


def test_parse_host_set() -> None:
    assert parse_host_set(["paths.data=/d", "paths.data=/d"]) == {"paths.data": "/d"}
    with pytest.raises(HostSetError, match="given twice"):
        parse_host_set(["paths.data=/a", "paths.data=/b"])
    assert parse_host_set(["services.lab.url=https://x?a=b"]) == {
        "services.lab.url": "https://x?a=b"
    }


_MISMATCH = (
    "port 1: rewards 'sucrose', but valve 1 was calibrated with 'water'; "
    "the volumes follow that calibration"
)


def test_a_task_run_whose_port_rewards_another_substance_warns(
    tmp_path: Path,
) -> None:
    machine = _machine()
    machine["boxes"]["box"]["ports"][1]["reward"]["substance"] = "sucrose"
    bound = bind(_run(_tree(tmp_path, machine)), _host(), simulate=True, claims=CLAIMS)
    assert bound.substance_mismatches == (_MISMATCH,)
    assert _MISMATCH in bound.warnings


@pytest.mark.parametrize(
    "procedure", ["calibrate_liquid_static", "calibrate_liquid_dynamic", "flush"]
)
def test_a_procedure_is_not_compared_for_substance(
    tmp_path: Path, procedure: str
) -> None:
    machine = _machine()
    machine["boxes"]["box"]["ports"][1]["reward"]["substance"] = "sucrose"
    document = load_config(_tree(tmp_path, machine), claims=CLAIMS).document
    run = resolve(
        document,
        RunRequest.procedure_run("s", procedure),
        package_defaults={},
        known_procedures=[procedure],
        claims=CLAIMS,
    ).run
    bound = bind(run, _host(), simulate=True, claims=CLAIMS)
    assert bound.substance_mismatches == ()
    assert not any("rewards 'sucrose'" in w for w in bound.warnings)


def test_a_check_run_and_a_calibration_task_are_not_compared_for_substance(
    tmp_path: Path,
) -> None:
    machine = _machine()
    machine["boxes"]["box"]["ports"][1]["reward"]["substance"] = "sucrose"
    document = load_config(_tree(tmp_path, machine), claims=CLAIMS).document
    check = resolve(document, RunRequest.check_run("s"), claims=CLAIMS).run
    assert bind(check, _host(), simulate=True, claims=CLAIMS).substance_mismatches == ()
    calibration = resolve(
        document,
        RunRequest.session("s", "s001", "_calibration_x"),
        package_defaults={},
        known_tasks=["_calibration_x"],
        claims=CLAIMS,
    ).run
    bound = bind(calibration, _host(), simulate=True, claims=CLAIMS)
    assert bound.substance_mismatches == ()


# ------------------------------------------------------------------ camera agents


class _Rce(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: Any = None


CAMERA_CLAIMS = claim_set(
    ClaimSet.build(
        [
            SectionClaim("services.lab", _Service, owner="", version=""),
            SectionClaim(
                "devices.*[type=cameras].groups.*[backend=rce].settings",
                _Rce,
                file_fields=("config",),
                owner="",
                version="",
            ),
        ]
    )
)
URL_A = "http://agent-a.example.invalid:8876/api/v1"
URL_B = "http://agent-b.example.invalid:8876/api/v1"


@pytest.fixture
def camera_run(tmp_path: Path) -> Any:
    group = {"name": "rce", "backend": "rce", "settings": {"config": "cams.yaml"}}
    machine = _machine()
    machine["devices"]["cams"] = {"type": "cameras", "groups": [group]}
    root = _tree(tmp_path / "tree", machine)
    setup = yaml.safe_load((root / "setups/s.yaml").read_text(encoding="utf-8"))
    setup["setups"]["s"]["uses"]["cameras"] = "cams"
    (root / "setups/s.yaml").write_text(yaml.safe_dump(setup), encoding="utf-8")
    agents = {
        name: {"camera_config": {"description": name}}
        for name in ("agent-a", "agent-b")
    }
    (root / "cams.yaml").write_text(
        yaml.safe_dump({"agents": agents}), encoding="utf-8"
    )
    from murineshiftwork.config.resolve import file_reference_loader

    document = load_config(root, claims=CAMERA_CLAIMS).document
    return resolve(
        document,
        RunRequest.session("s", "s001", "t"),
        package_defaults={},
        known_tasks=["t"],
        claims=CAMERA_CLAIMS,
        load_reference=file_reference_loader(root),
    ).run


def _agents(**more: Any) -> dict:
    return {"agent-a": {"url": URL_A}, "agent-b": {"url": URL_B}, **more}


def test_camera_agent_addresses_come_from_the_host_file(
    camera_run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from murineshiftwork.logic.config.models import CameraGroup

    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "none.yaml"))
    (tmp_path / "none.yaml").write_text("schema_version: 3\nmachine: rig\n")
    monkeypatch.setenv("MSW_SECRET_CAMERA_AGENT_TOKEN", "tok-1")
    token = {"secret": "camera_agent_token"}
    host = _host(services={"camera_agents": _agents(token=token)})
    bound = bind(camera_run, host, simulate=True, claims=CAMERA_CLAIMS)
    assert bound.camera_agents == {
        "cams": {"rce": {"agent-a": {"url": URL_A}, "agent-b": {"url": URL_B}}}
    }
    record = bound.to_record(NOW)
    assert record.services["camera_agents.agent-a"] == URL_A
    assert record.endpoints == {
        "services.camera_agents.agent-a.url": "host file",
        "services.camera_agents.agent-b.url": "host file",
    }
    assert record.secrets == {"camera_agent_token": "env"}
    assert "tok-1" not in record.to_json()
    assert URL_A not in camera_run.to_json()  # the resolved run names agents only
    (group,) = bound.with_camera_agents(
        [CameraGroup(name="rce", backend="rce", settings={"config": "cams.yaml"})]
    )
    assert group.settings["agents"] == {
        "agent-a": {"url": URL_A},
        "agent-b": {"url": URL_B},
    }
    assert group.settings["token"].reveal() == "tok-1"
    assert "agents" not in bound.devices["cams"]["groups"][0]["settings"]


def test_a_named_camera_agent_missing_from_the_host_file_is_refused(
    camera_run: Any,
) -> None:
    host = _host(services={"camera_agents": {"agent-a": {"url": URL_A}}})
    with pytest.raises(BindError) as exc:
        bind(camera_run, host, simulate=True, claims=CAMERA_CLAIMS)
    assert exc.value.problems == [
        "camera agent 'agent-b' (devices.cams, group rce) has no address on this "
        "host; add services.camera_agents.agent-b.url to the host file"
    ]


def test_host_set_gives_a_camera_agent_address_for_one_run(camera_run: Any) -> None:
    host = _host(services={"camera_agents": {"agent-a": {"url": URL_A}}})
    bound = bind(
        camera_run,
        host,
        simulate=True,
        claims=CAMERA_CLAIMS,
        host_set=[f"services.camera_agents.agent-b.url={URL_B}"],
    )
    assert bound.camera_agents["cams"]["rce"]["agent-b"] == {"url": URL_B}
    assert bound.to_record(NOW).endpoints == {
        "services.camera_agents.agent-a.url": "host file",
        "services.camera_agents.agent-b.url": "cli:--host-set",
    }


@pytest.mark.parametrize(
    ("item", "message"),
    [
        (
            "services.camera_agents.agent-z.url=http://z",
            "no camera group of the run names agent 'agent-z'",
        ),
        ("services.camera_agents.agent-a=http://z", "a camera agent's address is"),
        ("services.camera_agents.token=x", "secrets are never given on the command"),
    ],
)
def test_host_set_refuses_camera_agent_keys(
    camera_run: Any, item: str, message: str
) -> None:
    host = _host(services={"camera_agents": _agents()})
    with pytest.raises(BindError, match=re.escape(message)):
        bind(camera_run, host, simulate=True, claims=CAMERA_CLAIMS, host_set=[item])


def test_a_camera_check_binds_only_the_secrets_the_cameras_use(
    camera_run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "none.yaml"))
    (tmp_path / "none.yaml").write_text("schema_version: 3\nmachine: rig\n")
    monkeypatch.delenv("MSW_SECRET_LAB_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    token = {"secret": "camera_agent_token"}
    host = _host(
        services={
            "lab": {"token": {"secret": "lab_token"}},
            "camera_agents": _agents(token=token),
        }
    )
    monkeypatch.setenv("MSW_SECRET_CAMERA_AGENT_TOKEN", "tok-1")
    with pytest.raises(BindError, match="secret lab_token"):
        bind(camera_run, host, simulate=True, claims=CAMERA_CLAIMS)
    bound = bind(
        camera_run,
        host,
        simulate=True,
        claims=CAMERA_CLAIMS,
        secrets_for=("cameras",),
    )
    assert bound.secrets == {"camera_agent_token": "env"}
    from murineshiftwork.logic.config.models import CameraGroup

    (group,) = bound.with_camera_agents(
        [CameraGroup(name="rce", backend="rce", settings={"config": "cams.yaml"})]
    )
    assert group.settings["token"].reveal() == "tok-1"
    monkeypatch.delenv("MSW_SECRET_CAMERA_AGENT_TOKEN")
    with pytest.raises(BindError, match="secret camera_agent_token"):
        bind(
            camera_run,
            host,
            simulate=True,
            claims=CAMERA_CLAIMS,
            secrets_for=("cameras",),
        )


def test_secrets_for_names_sections_or_entries(
    run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(tmp_path / "none.yaml"))
    (tmp_path / "none.yaml").write_text("schema_version: 3\nmachine: rig\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MSW_SECRET_LAB_TOKEN", raising=False)
    host = _host(services={"lab": {"token": {"secret": "lab_token"}}})
    bound = bind(run, host, simulate=True, claims=CLAIMS, secrets_for=())
    assert bound.secrets == {}
    bound = bind(run, host, simulate=True, claims=CLAIMS, secrets_for=("devices",))
    assert "services" not in bound._filled
    with pytest.raises(BindError, match="secret lab_token"):
        bind(run, host, simulate=True, claims=CLAIMS, secrets_for=("services.lab",))


def _flush_run(valves: Any, source: Any, preset: str | None = None) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        settings={"procedures": {"flush": {"valves": valves, "open_s": 1.0}}},
        uses={"box": "box-1"},
        boxes={"box-1": {"valves": {1: {}, 3: {}}}},
        machine=SimpleNamespace(name="rig"),
        provenance={"/settings/procedures/flush/valves": source},
        procedure=SimpleNamespace(name="flush", preset=preset),
    )


@pytest.mark.parametrize(
    "source, preset, where",
    [
        (
            {"level": "preset", "origin": "procedures/flush.yaml"},
            "seq_fill",
            "preset seq_fill",
        ),
        ({"level": "run", "origin": "cli:--set"}, None, "-ts"),
        ({"level": "setup", "origin": "setups/s.yaml"}, None, "setups/s.yaml"),
    ],
)
def test_a_flush_valve_the_box_does_not_declare_is_refused(
    source: dict, preset: str | None, where: str
) -> None:
    from types import SimpleNamespace

    from murineshiftwork.logic.bind import undeclared_valves

    run = _flush_run([2, 1, 6, 3, 7], SimpleNamespace(**source), preset)
    assert undeclared_valves(run) == [
        f"flush valves [2, 6, 7] are not on box box-1 of rig ({where}); "
        "the box declares [1, 3]"
    ]


def test_a_flush_list_of_declared_valves_passes() -> None:
    from types import SimpleNamespace

    from murineshiftwork.logic.bind import undeclared_valves

    source = SimpleNamespace(level="preset", origin="pkg:flush")
    assert undeclared_valves(_flush_run([3, 1], source, "fill")) == []
    run = _flush_run([1], source)
    run.settings = {"procedures": {"flush": {"open_s": 1.0}}}  # the box's valves
    assert undeclared_valves(run) == []


def test_bind_refuses_an_undeclared_flush_valve(run: Any) -> None:
    from types import SimpleNamespace

    from murineshiftwork.config.frozen import thaw

    settings = {**thaw(run.settings), "procedures": {"flush": {"valves": [1, 6]}}}
    source = SimpleNamespace(level="run", origin="cli:--set")
    flush = run.model_copy(
        update={
            "settings": settings,
            "provenance": {"/settings/procedures/flush/valves": source},
        }
    )
    with pytest.raises(BindError) as exc:
        bind(flush, _host(), simulate=True, claims=CLAIMS, now=NOW)
    assert exc.value.problems == [
        "flush valves [6] are not on box box of rig (-ts); the box declares [1]"
    ]
    assert str(exc.value) == (
        "the run cannot be bound on this host: flush valves [6] are not on box "
        "box of rig (-ts); the box declares [1]"
    )
