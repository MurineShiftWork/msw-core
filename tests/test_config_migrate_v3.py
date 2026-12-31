"""``msw config migrate`` and ``msw config equivalence`` on a small generic tree."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.resolve")

from murineshiftwork.config.layered import load_layered  # noqa: E402

from murineshiftwork.cli.parser import parse_args  # noqa: E402
from murineshiftwork.logic.migrate import equivalence as eq  # noqa: E402
from murineshiftwork.logic.migrate import tree  # noqa: E402
from murineshiftwork.logic.migrate.aliases import AliasTable  # noqa: E402

SUBJECT = "s001_m0001"
KEY = "s001"

ALIASES = {
    "common": {
        "config_dir": {
            "status": "derived-at-bind",
            "from": ["host.paths.config"],
            "bind": {"rule": "host_path", "name": "config"},
        },
        "barcode_bit_duration_ms": {
            "status": "renamed",
            "to": "settings.barcode.bit_duration_s",
            "convert": "ms_to_s",
        },
        "legacy_file": {"status": "dropped", "reason": "unused"},
        "run.serial_port_bpod": {
            "status": "derived-at-bind",
            "from": ["entities.bpod.port"],
            "bind": {"rule": "port", "role": "bpod"},
        },
        "valve_s_for_ul": {
            "status": "derived-at-bind",
            "from": ["entities.box.valves"],
            "bind": {"rule": "valve_callable", "samples": "valve_samples"},
        },
    },
    "tasks": {
        "task-a": {
            "keys": {
                "reward_ul": {
                    "status": "renamed",
                    "to": "settings.tasks.task-a.reward",
                    "convert": "amount_ul",
                },
                "BNC_SYNC": {
                    "status": "derived-at-bind",
                    "from": ["entities.box.bnc"],
                    "bind": {
                        "rule": "box_function",
                        "table": "bnc",
                        "function": "sync_out",
                    },
                },
            },
            "moved": ["n_trials", "window"],
        },
        "task-b": {"moved": ["n_trials"]},
    },
}

CAL = {
    "1": {
        "updated": "2026-01-02T10:00:00",
        "points": [[0.01, 0.5], [0.05, 2.0], [0.1, 4.5]],
    },
}


def _map(**extra) -> dict:
    data = {
        "map_version": 1,
        "calibration_timezone": "UTC",
        "machines": {
            "rig-a": {
                "os": "linux",
                "settings": {
                    "calibration_policy": {
                        "stale_days": 180,
                        "fit_model": "exponential",
                    }
                },
                "devices": {
                    "bpod": {
                        "type": "bpod",
                        "port": "COM1",
                        "from": "setups/setup-a.yaml devices.bpod",
                    },
                    "speaker": {"type": "sound", "device": "default"},
                },
                "boxes": {
                    "box-a": {
                        "copy_valves": "setups/setup-a.yaml calibrations.bpod_valve",
                        "ports": {
                            1: {"reward": {"modality": "liquid", "substance": "water"}}
                        },
                        "bnc": {1: "sync_out"},
                    }
                },
            }
        },
        "setups": {
            "setup-a": {
                "machine": "rig-a",
                "uses": {"bpod": "bpod", "box": "box-a", "sound": "speaker"},
            }
        },
        "expected_differences": [],
        "excluded": {"setups": ["setup-x"]},
    }
    data.update(extra)
    return data


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.fixture
def v2(tmp_path: Path) -> Path:
    root = tmp_path / "v2"
    _write(
        root / "setups" / "setup-a.yaml",
        {
            "name": "setup-a",
            "devices": {"bpod": {"type": "bpod", "port": "COM1"}},
            "calibrations": {"bpod_valve": CAL},
            "task_overrides": {
                "task-a": {"barcode_bit_duration_ms": 100.0, "window": 3},
                "task-b": {"barcode_bit_duration_ms": 100.0},
            },
        },
    )
    _write(root / "setups" / "setup-x.yaml", {"name": "setup-x"})
    _write(
        root / "subjects" / f"{SUBJECT}.yaml",
        {
            "name": SUBJECT,
            "registered": "",
            "task_overrides": {"task-a": {"reward_ul": 2.5, "legacy_file": "x"}},
            "task_state": {"task-a": {"level": 3}},
        },
    )
    _write(
        root / "tasks" / "task-a" / "task.yaml",
        {"default": {"n_trials": 50}, "mode": {"short": {"n_trials": 10}}},
    )
    return root


def _plan(v2: Path, map_data=None, aliases=None) -> tree.Plan:
    return tree.plan_migration(v2, map_data or _map(), aliases or ALIASES)


def test_migrate_ignores_the_state_lock_in_the_tree(v2: Path, tmp_path: Path) -> None:
    plan = _plan(v2)
    out = tmp_path / "v3"
    written = tree.write(plan, tree.render(plan), out)
    assert out / ".gitignore" in written
    lines = (out / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "state/.lock" in lines
    assert load_layered(out).document.setups  # the loader does not read it


def test_migrate_writes_fragments_the_loader_reads(v2: Path, tmp_path: Path) -> None:
    plan = _plan(v2)
    assert plan.ok, plan.refusals
    texts = tree.render(plan)
    assert tree.validate(texts) == []
    out = tmp_path / "v3"
    tree.write(plan, texts, out)
    loaded = load_layered(out)
    doc, raw = loaded.document, loaded.raw

    setup = doc.setups["setup-a"]
    assert setup.machine == "rig-a"
    # a task's keys sit in the owner's file as a top-level overlay section; shared
    # keys from per-task overrides stay with their tasks, in seconds
    setup_file = yaml.safe_load(
        (out / "setups" / "setup-a.yaml").read_text().split("---\n", 1)[1]
    )
    assert set(setup_file) == {"schema_version", "setups", "tasks"}
    assert "settings" not in setup_file["setups"]["setup-a"]
    overlays = raw["setups"]["setup-a"]["tasks"]
    assert {t: b["settings"]["barcode"] for t, b in overlays.items()} == {
        "task-a": {"bit_duration_s": pytest.approx(0.1)},
        "task-b": {"bit_duration_s": pytest.approx(0.1)},
    }
    assert overlays["task-a"]["settings"]["window"] == 3
    assert "setup-x" not in doc.setups

    subject = doc.subjects[KEY]
    assert raw["subjects"][KEY]["tasks"] == {
        "task-a": {"settings": {"reward": {"amount": 2.5, "unit": "ul"}}}
    }
    assert subject.identity.registered is None
    # the v2 name is the folder name: the key is the subject id, the rest fields
    assert subject.identity.fields()["animal_id"] == "m0001"
    assert subject.id == tree.entity_id("subject", SUBJECT)  # id unchanged
    assert subject.state.tasks == {"task-a": {"level": 3}}
    # where runs write it afterwards, read after subjects/
    assert (out / "state" / f"{KEY}.yaml").is_file()
    assert not list((out / "subjects").glob("*.state.yaml"))

    valve = doc.machines["rig-a"].boxes["box-a"].valves[1].calibration
    assert valve is not None and valve.points[1].volume_ul == 2.0
    assert valve.measured_at.utcoffset() is not None
    assert raw["tasks"]["task-a"]["modes"]["short"] == {"n_trials": 10}


def test_ids_are_stable_across_runs(v2: Path) -> None:
    first, second = _plan(v2), _plan(v2)
    assert first.files == second.files
    machine = first.files["machines/rig-a.yaml"]["machines"]["rig-a"]
    assert machine["id"] == tree.entity_id("machine", "rig-a")
    assert machine["namespace"] == "msw"  # every machine names it: no run defaults


def test_migrate_takes_a_builtin_namespace_only(v2: Path) -> None:
    with pytest.raises(tree.MigrationError, match="--namespace: namespace 'x.yaml'"):
        tree.plan_migration(v2, _map(), ALIASES, namespace="x.yaml")


def test_a_setups_shared_keys_stay_with_their_task(v2: Path) -> None:
    setup = yaml.safe_load((v2 / "setups" / "setup-a.yaml").read_text())
    setup["task_overrides"]["task-b"]["barcode_bit_duration_ms"] = 35.0
    _write(v2 / "setups" / "setup-a.yaml", setup)
    plan = _plan(v2)
    assert plan.ok, plan.refusals
    settings = plan.files["setups/setup-a.yaml"]["setups"]["setup-a"]["settings"]
    assert "barcode" not in settings  # v2 gave it to the tasks, not the setup
    by_task = settings["by_task"]
    assert by_task["task-b"]["barcode"]["bit_duration_s"] == 0.035
    assert by_task["task-a"]["barcode"]["bit_duration_s"] != 0.035

    decided = _map()
    decided["setups"]["setup-a"]["settings"] = {"barcode": {"bit_duration_s": 0.1}}
    plan = _plan(v2, decided)
    assert plan.ok
    settings = plan.files["setups/setup-a.yaml"]["setups"]["setup-a"]["settings"]
    assert settings["barcode"] == {"bit_duration_s": 0.1}
    assert all("barcode" not in b for b in (settings.get("by_task") or {}).values())
    assert any("the map sets it for the setup" in n for n in plan.notes)


def test_a_subjects_conflicting_shared_key_is_refused(v2: Path) -> None:
    subjects = sorted((v2 / "subjects").glob("*.yaml"))
    path = subjects[0]
    subject = yaml.safe_load(path.read_text()) or {}
    subject["task_overrides"] = {
        "task-a": {"barcode_bit_duration_ms": 50.0},
        "task-b": {"barcode_bit_duration_ms": 35.0},
    }
    _write(path, subject)
    plan = _plan(v2)
    assert any("barcode.bit_duration_s differs per task" in r for r in plan.refusals)


def test_a_setup_value_wins_over_the_site_task_value(v2: Path, tmp_path: Path) -> None:
    _write(v2 / "tasks" / "task-a" / "task.yaml", {"default": {"window": 9}})
    plan = _plan(v2)
    assert plan.ok, plan.refusals
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    checker = eq.Equivalence(out, _map(), ALIASES, {})
    combo = {"task": "task-a", "mode": "", "setup": "setup-a", "subject": SUBJECT}
    run = checker.resolve_combo(combo)
    assert run.settings["tasks"]["task-a"]["window"] == 3
    assert run.provenance["/settings/tasks/task-a/window"].level == "setup"


def test_unaliased_key_and_stale_map_are_refused(v2: Path) -> None:
    _write(v2 / "tasks" / "task-a" / "task.yaml", {"default": {"unknown_key": 1}})
    stale = _map()
    stale["machines"]["rig-a"]["devices"]["bpod"]["port"] = "COM9"
    plan = _plan(v2, stale)
    assert any("unknown_key: no alias" in r for r in plan.refusals)
    assert any("port 'COM9'" in r for r in plan.refusals)


def test_barcode_relocation_needs_a_resolution(v2: Path) -> None:
    _write(
        v2 / "tasks" / "task-b" / "task.yaml",
        {"default": {"barcode_bit_duration_ms": 100.0}},
    )
    entry: dict = {"v2": {"barcode_bit_duration_ms": 100.0}}
    plan = _plan(v2, _map(barcode_relocations={"task-b": entry}))
    assert any("has no resolution" in r for r in plan.refusals)
    entry["resolution"] = "package_default"
    plan = _plan(v2, _map(barcode_relocations={"task-b": entry}))
    assert plan.ok, plan.refusals
    assert "tasks/task-b.yaml" not in plan.files


def test_alias_conversions_round_trip() -> None:
    table = AliasTable(ALIASES)
    alias = table.lookup("task-a", "reward_ul")
    assert alias is not None
    assert alias.to_v2(alias.to_v3(2.5)) == 2.5
    barcode = table.lookup("task-b", "barcode_bit_duration_ms")
    assert barcode is not None and barcode.to_v3(35.0) == pytest.approx(0.035)
    assert table.lookup_prefix("task-a", "window.x") == (
        table.lookup("task-a", "window"),
        "x",
    )


def _baseline(
    root: Path, task: str, mode: str, settings: dict, provenance: list[str], run: dict
) -> None:
    record = {
        "combination": {
            "task": task,
            "mode": mode,
            "setup": "setup-a",
            "subject": SUBJECT,
        },
        "settings": settings,
        "provenance": dict.fromkeys(provenance, "x"),
        "run": run,
        "valve_s_for_ul": {},
    }
    path = root / task / (mode or "_no_mode") / "setup-a" / f"{SUBJECT}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def _checker(v2: Path, tmp_path: Path, map_data: dict) -> eq.Equivalence:
    plan = _plan(v2, map_data)
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    packages = tmp_path / "packages"
    _write(
        packages / "task-a" / "task.yaml",
        {"version": 2, "default": {"n_trials": 20, "window": 1, "BNC_SYNC": 1}},
    )
    return eq.Equivalence(out, map_data, ALIASES, eq.find_task_dirs([packages]))


def test_equivalence_counts_equal_expected_and_unexpected(
    v2: Path, tmp_path: Path
) -> None:
    base = tmp_path / "baseline"
    keys = [
        "n_trials",
        "window",
        "reward_ul",
        "barcode_bit_duration_ms",
        "BNC_SYNC",
        "config_dir",
        "legacy_file",
    ]
    good = {
        "n_trials": 50,
        "window": 3,
        "reward_ul": 2.5,
        "barcode_bit_duration_ms": 100.0,
        "BNC_SYNC": 1,
        "config_dir": "<config_dir>",
        "legacy_file": "",
    }
    _baseline(base, "task-a", "", good, keys, {"serial_port_bpod": "COM1"})
    _baseline(
        base,
        "task-a",
        "short",
        {**good, "n_trials": 11},
        keys,
        {"serial_port_bpod": "COM1"},
    )
    map_data = _map(
        expected_differences=[
            {"id": "short-trials", "tasks": ["task-a"], "keys": ["n_trials"]}
        ]
    )
    report = _checker(v2, tmp_path, map_data).run(base)
    assert (report.equal, report.expected, report.unexpected) == (1, 1, 0)
    assert report.expected_by_id["short-trials"] == 1

    report = _checker(v2, tmp_path / "again", _map()).run(base)
    assert (report.equal, report.unexpected) == (1, 1)
    ((task, key, kind, _),) = report.groups
    assert (task, key, kind) == ("task-a", "n_trials", "changed")
    text = eq.render_report(report, "report")
    assert "task-a: `n_trials` changed (1 records)" in text


@pytest.mark.parametrize("declared", [True, False])
def test_a_key_the_run_would_not_hand_the_task_is_missing(
    v2: Path, tmp_path: Path, declared: bool
) -> None:
    """A v2 key whose value the run can rebuild but does not hand the task (the
    package does not declare it and the runner does not inject it) is missing."""
    aliases: dict[str, Any] = copy.deepcopy(ALIASES)
    # BNC_SYNC is known to the table only as a shared runtime key, as when a task's
    # own entry is removed
    aliases["common"]["BNC_SYNC"] = aliases["tasks"]["task-a"]["keys"].pop("BNC_SYNC")
    plan = tree.plan_migration(v2, _map(), aliases)
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    packages = tmp_path / "packages"
    default = {"n_trials": 20, "window": 1, **({"BNC_SYNC": 1} if declared else {})}
    _write(packages / "task-a" / "task.yaml", {"version": 2, "default": default})
    checker = eq.Equivalence(out, _map(), aliases, eq.find_task_dirs([packages]))
    base = tmp_path / "baseline"
    keys = ["n_trials", "window", "reward_ul", "barcode_bit_duration_ms", "BNC_SYNC"]
    values = {
        "n_trials": 50,
        "window": 3,
        "reward_ul": 2.5,
        "barcode_bit_duration_ms": 100.0,
        "BNC_SYNC": 1,
    }
    _baseline(base, "task-a", "", values, keys, {"serial_port_bpod": "COM1"})
    report = checker.run(base)
    if declared:
        assert (report.equal, report.unexpected) == (1, 0)
    else:
        assert report.unexpected == 1
        ((task, key, kind, _),) = report.groups
        assert (task, key, kind) == ("task-a", "BNC_SYNC", "missing")


def test_the_runtime_keys_are_the_ones_the_run_injects() -> None:
    from murineshiftwork.cli.evaluate import _extra_injections_from_args
    from murineshiftwork.logic.migrate.view import RUNTIME_KEYS

    args = dict.fromkeys(RUNTIME_KEYS, "x")
    assert set(_extra_injections_from_args(args)) | {"valve_s_for_ul"} == RUNTIME_KEYS


def test_cli_migrate_dry_run_and_write(v2: Path, tmp_path: Path, capsys) -> None:
    map_file, alias_file = tmp_path / "map.yaml", tmp_path / "aliases.yaml"
    _write(map_file, _map())
    _write(alias_file, ALIASES)
    common = [
        "config",
        "migrate",
        str(v2),
        "--map",
        str(map_file),
        "--aliases",
        str(alias_file),
    ]
    args = parse_args(args=common)
    args["func"](**args)
    assert "dry run: nothing written" in capsys.readouterr().out
    out = tmp_path / "out"
    args = parse_args(args=[*common, "--write", str(out)])
    args["func"](**args)
    assert (out / "setups" / "setup-a.yaml").is_file()
    assert load_layered(out).document.setups["setup-a"].machine == "rig-a"


def test_procedure_task_resolves_as_a_procedure_run(v2: Path, tmp_path: Path) -> None:
    aliases = copy.deepcopy(ALIASES)
    aliases["tasks"]["flush-task"] = {
        "procedure": "flush",
        "keys": {
            "OPEN_MS": {
                "status": "renamed",
                "to": "procedures.flush.settings.open_s",
                "convert": "ms_to_s",
            },
            "CYCLES": {"status": "renamed", "to": "procedures.flush.settings.cycles"},
        },
    }
    _write(
        v2 / "tasks" / "flush-task" / "task.yaml",
        {"default": {"OPEN_MS": 500}, "mode": {"long": {"OPEN_MS": 2000, "CYCLES": 3}}},
    )
    map_data = _map(
        procedures={
            "flush": {
                "requires": ["bpod", "box"],
                "from_task": "flush-task",
                "settings": {"open_s": 0.5},
                "presets": {"long": {"open_s": 2.0, "cycles": 3}},
            }
        },
    )
    map_data["machines"]["rig-a"]["boxes"]["box-a"]["procedures"] = {
        "flush": {"line": "pump"}
    }
    plan = _plan(v2, map_data, aliases)
    assert plan.ok, plan.refusals
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    raw = load_layered(out).raw
    assert raw["procedures"]["flush"]["presets"]["long"] == {"open_s": 2.0, "cycles": 3}
    # the box's procedure facts reach every setup that uses the box
    assert raw["setups"]["setup-a"]["procedures"] == {
        "flush": {"settings": {"line": "pump"}}
    }

    packages = tmp_path / "packages"
    _write(packages / "flush-task" / "task.yaml", {"default": {"CYCLES": 1}})
    checker = eq.Equivalence(out, map_data, aliases, eq.find_task_dirs([packages]))
    assert checker.problems == []
    base = tmp_path / "baseline"
    keys = ["OPEN_MS", "CYCLES"]
    _baseline(base, "flush-task", "", {"OPEN_MS": 500.0, "CYCLES": 1}, keys, {})
    _baseline(base, "flush-task", "long", {"OPEN_MS": 2000.0, "CYCLES": 4}, keys, {})
    report = checker.run(base)
    # the setup's per-task barcode no longer reaches the procedure run
    assert (report.expected, report.unexpected) == (0, 1)
    unexpected = [g for g in report.groups if g[1] == "CYCLES"]
    assert [g[:3] for g in unexpected] == [("flush-task", "CYCLES", "changed")]


# --- written output: idempotent, host files, notes -----------------------------------


def _body(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n", 1)[-1])


def _write_tree(v2: Path, out: Path, map_data=None) -> tree.Plan:
    plan = _plan(v2, map_data)
    assert plan.ok, plan.refusals
    tree.write(plan, tree.render(plan), out)
    return plan


def test_writing_twice_gives_byte_identical_trees(v2: Path, tmp_path: Path) -> None:
    _write_tree(v2, tmp_path / "one")
    _write_tree(v2, tmp_path / "two")
    one = {
        p.relative_to(tmp_path / "one"): p.read_bytes()
        for p in sorted((tmp_path / "one").rglob("*"))
        if p.is_file()
    }
    two = {
        p.relative_to(tmp_path / "two"): p.read_bytes()
        for p in sorted((tmp_path / "two").rglob("*"))
        if p.is_file()
    }
    assert one == two and one


def _with_host_values(v2: Path) -> dict:
    setup = yaml.safe_load((v2 / "setups" / "setup-a.yaml").read_text())
    setup["cameras"] = {"bonsai_exe": "C:\\Bonsai\\Bonsai.exe"}
    setup["open_ephys_url"] = "oe-host"
    _write(v2 / "setups" / "setup-a.yaml", setup)
    data = _map()
    rig = data["machines"]["rig-a"]
    rig["paths"] = {
        "bonsai_exe": {
            "host_file": True,
            "from": "setups/setup-a.yaml cameras.bonsai_exe",
        }
    }
    rig["services"] = {
        "openephys": {"url": {"from": "setups/setup-a.yaml open_ephys_url"}}
    }
    return data


def _hosts(v2: Path, tmp_path: Path, map_data: dict) -> tuple[Path, tree.Plan]:
    out = tmp_path / "v3"
    plan = _write_tree(v2, out, map_data)
    hosts = tmp_path / "hosts"
    texts = tree.render_hosts(plan)
    assert tree.validate_hosts(texts) == []
    tree.write_hosts(texts, hosts, out)
    return hosts, plan


def test_host_values_go_to_the_host_file_only(v2: Path, tmp_path: Path) -> None:
    from murineshiftwork.config.host import load_host_file

    hosts, _ = _hosts(v2, tmp_path, _with_host_values(v2))
    out = tmp_path / "v3"
    assert not (out / "host").exists()
    host = load_host_file(hosts / "rig-a.yaml")
    assert host.machine == "rig-a"
    assert host.paths == {"bonsai_exe": "C:\\Bonsai\\Bonsai.exe"}
    assert host.services == {"openephys": {"url": "oe-host"}}
    machine = load_layered(out).document.machines["rig-a"]
    assert machine.services == {"openephys": {}}  # the endpoint is a host fact
    assert machine.paths == {}
    text = (out / "machines" / "rig-a.yaml").read_text(encoding="utf-8")
    assert "oe-host" not in text and "Bonsai.exe" not in text


def test_a_secret_reference_goes_to_the_host_file(v2: Path, tmp_path: Path) -> None:
    data = _with_host_values(v2)
    data["machines"]["rig-a"]["services"]["svc"] = {"token": {"secret": "svc_token"}}
    hosts, plan = _hosts(v2, tmp_path, data)
    machine = _body(tmp_path / "v3" / "machines" / "rig-a.yaml")["machines"]["rig-a"]
    assert machine["services"]["svc"] == {}
    host = _body(hosts / "rig-a.yaml")
    assert host["services"]["svc"] == {"token": {"secret": "svc_token"}}
    assert "secrets" not in host  # where the secret comes from is the rig's
    todo = plan.host_todo["rig-a"]
    assert any(t.startswith("secrets.svc_token:") for t in todo)
    assert any(t.startswith("services.svc.url:") for t in todo)
    text = (hosts / "rig-a.yaml").read_text(encoding="utf-8")
    assert "# - secrets.svc_token:" in text


def test_an_empty_endpoint_is_left_out_of_the_host_file(
    v2: Path, tmp_path: Path
) -> None:
    data = _with_host_values(v2)
    setup = yaml.safe_load((v2 / "setups" / "setup-a.yaml").read_text())
    setup["open_ephys_url"] = ""
    _write(v2 / "setups" / "setup-a.yaml", setup)
    hosts, plan = _hosts(v2, tmp_path, data)
    assert "services" not in _body(hosts / "rig-a.yaml")
    assert "services.openephys.url: the openephys address" in plan.host_todo["rig-a"]


def test_every_machine_gets_a_host_file_naming_what_it_lacks(
    v2: Path, tmp_path: Path
) -> None:
    hosts, plan = _hosts(v2, tmp_path, _map())
    assert _body(hosts / "rig-a.yaml") == {"schema_version": 3, "machine": "rig-a"}
    assert plan.host_todo["rig-a"] == ["paths.data: the data directory of this host"]
    with pytest.raises(tree.MigrationError, match="inside the tree"):
        tree.write_hosts({}, tmp_path / "v3" / "host", tmp_path / "v3")


def test_camera_agent_addresses_move_to_the_host_file(v2: Path, tmp_path: Path) -> None:
    ensemble = {
        "settings": {"max_recording_duration_sec": 60.0},
        "agents": {
            "agent-a": {
                "api_url": "http://agent-a.example/api/v1",
                "api_token": "not-in-the-tree",
                "camera_config": {
                    "picamera2": {
                        "preview_stream": {"host": "agent-a.example", "port": 8001}
                    }
                },
            }
        },
    }
    _write(v2 / "device_configs" / "cameras" / "a.cameras.yaml", ensemble)
    data = _map()
    data["machines"]["rig-a"]["devices"]["cams"] = {
        "type": "cameras",
        "backend": "rce",
        "group": "rce",
        "rce": {"config": "${paths.config}/device_configs/cameras/a.cameras.yaml"},
    }
    data["setups"]["setup-a"]["uses"]["cameras"] = ["cams"]
    hosts, plan = _hosts(v2, tmp_path, data)
    host = _body(hosts / "rig-a.yaml")
    assert host["services"]["camera_agents"] == {
        "agent-a": {"url": "http://agent-a.example/api/v1"}
    }
    assert any(
        t.startswith("services.camera_agents.token") for t in plan.host_todo["rig-a"]
    )
    text = (
        tmp_path / "v3" / "device_configs" / "cameras" / "a.cameras.yaml"
    ).read_text()
    assert "agent-a.example" not in text and "not-in-the-tree" not in text
    written = yaml.safe_load(text)
    assert written["agents"]["agent-a"]["camera_config"]["picamera2"] == {
        "preview_stream": {}
    }
    assert written["settings"] == ensemble["settings"]


def test_a_camera_agent_address_loses_its_doubled_slash(
    v2: Path, tmp_path: Path
) -> None:
    ensemble = {"agents": {"agent-a": {"api_url": "http://agent-a.example:80//api/v1"}}}
    _write(v2 / "device_configs" / "cameras" / "a.cameras.yaml", ensemble)
    data = _map()
    data["machines"]["rig-a"]["devices"]["cams"] = {
        "type": "cameras",
        "backend": "rce",
        "group": "rce",
        "rce": {"config": "${paths.config}/device_configs/cameras/a.cameras.yaml"},
    }
    data["setups"]["setup-a"]["uses"]["cameras"] = ["cams"]
    hosts, _ = _hosts(v2, tmp_path, data)
    host = _body(hosts / "rig-a.yaml")
    assert host["services"]["camera_agents"] == {
        "agent-a": {"url": "http://agent-a.example:80/api/v1"}
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://a.example:80//api/v1", "http://a.example:80/api/v1"),
        ("http://a.example//api//v1/", "http://a.example/api/v1/"),
        ("http://a.example/api/v1", "http://a.example/api/v1"),
        ("a.example//api", "a.example/api"),
    ],
)
def test_agent_url_collapses_slashes_in_the_path_only(url: str, expected: str) -> None:
    assert tree._agent_url(url) == expected


def test_a_camera_config_is_named_relative_to_the_machine_file(
    v2: Path, tmp_path: Path
) -> None:
    ensemble = {"agents": {"agent-a": {"api_url": "http://agent-a.example/api/v1"}}}
    _write(v2 / "device_configs" / "cameras" / "a.cameras.yaml", ensemble)
    data = _map()
    data["machines"]["rig-a"]["devices"]["cams"] = {
        "type": "cameras",
        "backend": "rce",
        "group": "rce",
        "rce": {"config": "${paths.config}/device_configs/cameras/a.cameras.yaml"},
    }
    data["setups"]["setup-a"]["uses"]["cameras"] = ["cams"]
    out = tmp_path / "v3"
    _write_tree(v2, out, data)
    machine = _body(out / "machines" / "rig-a.yaml")["machines"]["rig-a"]
    (group,) = machine["devices"]["cams"]["groups"]
    assert group["settings"]["config"] == "../device_configs/cameras/a.cameras.yaml"
    combo = {"task": "task-a", "mode": "", "setup": "setup-a", "subject": SUBJECT}
    run = eq.Equivalence(out, data, ALIASES, {}).resolve_combo(combo)
    (group,) = run.devices["cams"]["groups"]
    assert (
        group["settings"]["config"]["file"] == "device_configs/cameras/a.cameras.yaml"
    )


def test_dropped_keys_are_noted(v2: Path) -> None:
    plan = _plan(v2)
    assert any("legacy_file" in note and "dropped" in note for note in plan.notes)


def test_a_resolve_names_each_values_file(v2: Path, tmp_path: Path) -> None:
    from murineshiftwork.config import RunSource

    plan = _plan(v2, _map())
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    source = RunSource(kind="git", revision="abc", dirty=True)
    checker = eq.Equivalence(out, _map(), ALIASES, {}, source=source)
    combo = {"task": "task-a", "mode": "", "setup": "setup-a", "subject": SUBJECT}
    run = checker.resolve_combo(combo)
    assert (run.source.revision, run.source.dirty) == ("abc", True)
    origins = {p.file for p in run.provenance.values()}
    assert "setups/setup-a.yaml" in origins
    assert "subjects/" + KEY + ".yaml" in origins


def test_run_files_alone_resolve_like_the_tree(v2: Path, tmp_path: Path) -> None:
    plan = _plan(v2, _map())
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    combo = {"task": "task-a", "mode": "", "setup": "setup-a", "subject": SUBJECT}
    in_tree = eq.Equivalence(out, _map(), ALIASES, {}).resolve_combo(combo)
    files = sorted(out.rglob("*.yaml"))
    alone = eq.Equivalence(None, _map(), ALIASES, {}, extra_files=files)
    run = alone.resolve_combo(combo)
    assert run.settings == in_tree.settings
    assert run.state == in_tree.state


GROUP_V2: list[dict[str, Any]] = [
    {
        "name": "cam_legacy",
        "backend": "cam_backend",
        "settings": {"config": "/srv/configs/device_configs/cameras/rig.yaml"},
        "units": [
            {"name": "top", "hw_id": "1001", "index": 0},
            {"name": "back", "hw_id": "1002", "index": 1},
        ],
    }
]
CAMERA_ENTRY: dict[str, Any] = {
    "id": "camera-group",
    "setups": ["setup-a"],
    "tasks": ["task-a"],
    "keys": ["run.camera_groups", "run.config_file_camera"],
    "rewrite": [
        {"prefix": "/srv/configs/", "to": "<config_dir>/"},
        {"field": "name", "from": "cam_legacy", "to": "cam"},
    ],
}
COMBO = {"setup": "setup-a", "task": "task-a", "subject": SUBJECT, "mode": ""}


def _group_v3(**unit_back) -> list:
    group = copy.deepcopy(GROUP_V2[0])
    group["name"] = "cam"
    group["settings"]["config"] = "<config_dir>/device_configs/cameras/rig.yaml"
    group["units"][1].update(unit_back)
    return [group]


def test_rewrite_pins_the_value_an_entry_explains(v2: Path, tmp_path: Path) -> None:
    checker = _checker(v2, tmp_path, _map(expected_differences=[CAMERA_ENTRY]))
    same_cameras = eq.Diff("run.camera_groups", "changed", GROUP_V2, _group_v3())
    assert checker.match(COMBO, same_cameras) == "camera-group"
    path = eq.Diff(
        "run.config_file_camera",
        "changed",
        "/srv/configs/device_configs/cameras/rig.yaml",
        "<config_dir>/device_configs/cameras/rig.yaml",
    )
    assert checker.match(COMBO, path) == "camera-group"
    # the backend is not a name: the field-limited rule leaves an equal string alone
    assert eq.rewrite(GROUP_V2, CAMERA_ENTRY["rewrite"])[0]["backend"] == "cam_backend"


@pytest.mark.parametrize(
    "mutation",
    [{"hw_id": "9999"}, {"index": 3}, {"name": "side"}],
)
def test_a_camera_mutation_is_unexpected(
    v2: Path, tmp_path: Path, mutation: dict
) -> None:
    checker = _checker(v2, tmp_path, _map(expected_differences=[CAMERA_ENTRY]))
    diff = eq.Diff("run.camera_groups", "changed", GROUP_V2, _group_v3(**mutation))
    assert checker.match(COMBO, diff) is None


def test_rewrite_entry_does_not_explain_another_path_or_kind(
    v2: Path, tmp_path: Path
) -> None:
    checker = _checker(v2, tmp_path, _map(expected_differences=[CAMERA_ENTRY]))
    other = eq.Diff(
        "run.config_file_camera",
        "changed",
        "/srv/configs/device_configs/cameras/rig.yaml",
        "<config_dir>/device_configs/cameras/other.yaml",
    )
    assert checker.match(COMBO, other) is None
    missing = eq.Diff("run.camera_groups", "missing", GROUP_V2, None)
    assert checker.match(COMBO, missing) is None


def test_entries_apply_only_to_their_setups_and_tasks(v2: Path, tmp_path: Path) -> None:
    refusal = {
        "id": "requires",
        "refusal": "RequirementError",
        "message": "requires roles",
        "setups": ["setup-a"],
        "tasks": ["task-b"],
    }
    checker = _checker(v2, tmp_path, _map(expected_differences=[refusal]))
    diff = eq.Diff("RequirementError", "refused", v3="requires roles ['scale']")
    assert checker.match({**COMBO, "task": "task-b"}, diff) == "requires"
    assert checker.match(COMBO, diff) is None
    assert checker.match({**COMBO, "task": "task-b", "setup": "setup-b"}, diff) is None


@pytest.mark.parametrize(
    "rules",
    [
        [],
        [{"from": "a"}],
        [{"from": "a", "prefix": "b", "to": "c"}],
        [{"from": "a", "to": "b", "where": "x"}],
        ["a"],
    ],
)
def test_malformed_rewrite_is_refused(v2: Path, tmp_path: Path, rules) -> None:
    entry = {"id": "bad", "keys": ["n_trials"], "rewrite": rules}
    with pytest.raises(ValueError, match="bad"):
        _checker(v2, tmp_path, _map(expected_differences=[entry]))


# --- keys migrate does not carry, schema 3 input, rules inside the tree --------------


@pytest.mark.parametrize(
    ("rel", "edit", "expect"),
    [
        ("setups/setup-a.yaml", {"lights": "on"}, "setups/setup-a.yaml:"),
        ("setups/setup-a.yaml", {"calibrations": {"scale_factor": 2}}, "scale_factor"),
        (f"subjects/{SUBJECT}.yaml", {"weight_g": 25.0}, "weight_g"),
        ("tasks/task-a/task.yaml", {"notes": "x"}, "tasks/task-a/task.yaml:"),
    ],
)
def test_a_v2_key_migrate_does_not_carry_is_refused_with_its_line(
    v2: Path, rel: str, edit: dict, expect: str
) -> None:
    path = v2 / rel
    data = yaml.safe_load(path.read_text())
    for key, value in edit.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
    _write(path, data)
    refusals = _plan(v2).refusals
    (hit,) = [r for r in refusals if "not a key migrate carries" in r]
    assert expect in hit
    line = int(hit.split(":", 2)[1])
    key = next(iter(edit))
    assert (
        path.read_text()
        .splitlines()[line - 1]
        .lstrip()
        .startswith(next(iter(edit[key])) if isinstance(edit[key], dict) else key)
    )


def test_a_device_key_the_map_does_not_state_is_refused(v2: Path) -> None:
    setup = yaml.safe_load((v2 / "setups" / "setup-a.yaml").read_text())
    setup["devices"]["bpod"]["baudrate"] = 115200
    _write(v2 / "setups" / "setup-a.yaml", setup)
    (hit,) = [r for r in _plan(v2).refusals if "baudrate" in r]
    assert hit.startswith("setups/setup-a.yaml:") and "does not state it" in hit
    data = _map()
    data["machines"]["rig-a"]["devices"]["bpod"]["baudrate"] = 115200
    assert _plan(v2, data).ok


def test_a_schema_3_tree_is_not_migrated(v2: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "v3"
    _write_tree(v2, out)
    with pytest.raises(tree.MigrationError, match="already a schema 3 tree"):
        _plan(out)
    map_file, alias_file = tmp_path / "map.yaml", tmp_path / "aliases.yaml"
    _write(map_file, _map())
    _write(alias_file, ALIASES)
    args = parse_args(
        args=["config", "migrate", str(out), "--map", str(map_file)]
        + ["--aliases", str(alias_file)]
    )
    with pytest.raises(SystemExit) as exc:
        args["func"](**args)
    assert exc.value.code == 2
    assert capsys.readouterr().err.strip().endswith("is already a schema 3 tree")


def test_rules_inside_the_v2_tree_are_refused(v2: Path, capsys) -> None:
    map_file, alias_file = v2 / "migrate" / "map.yaml", v2 / "migrate" / "aliases.yaml"
    _write(map_file, _map())
    _write(alias_file, ALIASES)
    args = parse_args(
        args=["config", "migrate", str(v2), "--map", str(map_file)]
        + ["--aliases", str(alias_file)]
    )
    with pytest.raises(SystemExit) as exc:
        args["func"](**args)
    assert exc.value.code == 2
    assert "inside the v2 tree" in capsys.readouterr().err


# --- one home for calibrations, the rules in the tree, --update ----------------------


def test_calibrations_live_in_state_and_the_box_declares_the_valve(
    v2: Path, tmp_path: Path
) -> None:
    out = tmp_path / "v3"
    _write_tree(v2, out)
    box = _body(out / "machines" / "rig-a.yaml")["machines"]["rig-a"]["boxes"]["box-a"]
    assert box["valves"] == {1: {}}
    state = _body(out / "state" / "machines.rig-a.yaml")
    cal = state["machines"]["rig-a"]["boxes"]["box-a"]["valves"][1]["calibration"]
    assert cal["points"][1] == {"open_s": 0.05, "volume_ul": 2.0}
    loaded = load_layered(out).document.machines["rig-a"].boxes["box-a"]
    assert loaded.valves[1].calibration is not None


def _cli(v2: Path, tmp_path: Path, *extra: str) -> None:
    map_file, alias_file = tmp_path / "map.yaml", tmp_path / "aliases.yaml"
    if not map_file.exists():
        _write(map_file, _map())
        _write(alias_file, ALIASES)
    args = parse_args(
        args=["config", "migrate", str(v2), "--map", str(map_file)]
        + ["--aliases", str(alias_file), *extra]
    )
    args["func"](**args)


def test_the_tree_carries_its_rules(v2: Path, tmp_path: Path) -> None:
    import hashlib

    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    rules = out / ".msw"
    assert (rules / "aliases.yaml").read_bytes() == (
        tmp_path / "aliases.yaml"
    ).read_bytes()
    meta = _body(rules / "migrate.yaml")
    assert meta["schema_version"] == "3.0"
    assert (
        meta["aliases_sha256"]
        == hashlib.sha256((tmp_path / "aliases.yaml").read_bytes()).hexdigest()
    )
    assert (
        meta["map_sha256"]
        == hashlib.sha256((rules / "map.yaml").read_bytes()).hexdigest()
    )


def _set_state(path: Path, subject: str, level: int, updated: str) -> None:
    data = _body(path)
    data["subjects"][subject]["state"]["tasks"]["task-a"] = {
        "level": level,
        "updated": updated,
    }
    path.write_text("# Written by msw\n" + yaml.safe_dump(data), encoding="utf-8")


def _relabel_map(tmp_path: Path, substance: str) -> None:
    data = _map()
    port = data["machines"]["rig-a"]["boxes"]["box-a"]["ports"][1]
    port["reward"]["substance"] = substance
    _write(tmp_path / "map.yaml", data)


def _tree_calibration(out: Path) -> dict:
    cal = _body(out / "state" / "machines.rig-a.yaml")
    return cal["machines"]["rig-a"]["boxes"]["box-a"]["valves"][1]["calibration"]


def test_update_relabels_a_substance_migrate_inferred(
    v2: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    assert _tree_calibration(out)["substance"] == "water"
    assert _tree_calibration(out)["provenance"]["source"] == "migrated"
    _relabel_map(tmp_path, "milkshake")
    capsys.readouterr()

    _cli(v2, tmp_path, "--update", str(out))
    printed = capsys.readouterr().out
    assert (
        "calibration rig-a/box-a valve 1: substance 'water' relabelled 'milkshake' "
        "(inferred by migrate from the port line)"
    ) in printed
    assert _tree_calibration(out)["substance"] == "milkshake"
    assert _tree_calibration(out)["provenance"] == {"source": "migrated"}


def test_update_keeps_a_substance_a_calibration_run_recorded(
    v2: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    cal_file = out / "state" / "machines.rig-a.yaml"
    cal = _body(cal_file)
    valve = cal["machines"]["rig-a"]["boxes"]["box-a"]["valves"][1]["calibration"]
    valve["measured_at"] = "2026-02-01T10:00:00+00:00"
    valve["provenance"] = {"source": "procedure", "run_id": "run-1"}
    cal_file.write_text(yaml.safe_dump(cal), encoding="utf-8")
    _relabel_map(tmp_path, "milkshake")
    capsys.readouterr()

    _cli(v2, tmp_path, "--update", str(out))
    assert "relabelled" not in capsys.readouterr().out
    kept = _tree_calibration(out)
    assert kept["substance"] == "water"
    assert kept["provenance"]["source"] == "procedure"


def test_update_keeps_the_newer_state_of_tree_and_v2(
    v2: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    state = out / "state" / f"{KEY}.yaml"
    _set_state(state, KEY, 7, "2026-03-01T10:00:00")  # a rig's run
    cal_file = out / "state" / "machines.rig-a.yaml"
    cal = _body(cal_file)
    valve = cal["machines"]["rig-a"]["boxes"]["box-a"]["valves"][1]["calibration"]
    valve["measured_at"] = "2026-02-01T10:00:00+00:00"  # a calibration run
    cal_file.write_text(yaml.safe_dump(cal), encoding="utf-8")
    subject = yaml.safe_load((v2 / "subjects" / f"{SUBJECT}.yaml").read_text())
    subject["task_state"]["task-a"] = {"level": 4, "updated": "2026-02-01T10:00:00"}
    _write(v2 / "subjects" / f"{SUBJECT}.yaml", subject)
    capsys.readouterr()

    _cli(v2, tmp_path, "--update", str(out))
    printed = capsys.readouterr().out
    assert "task-a: tree kept" in printed
    assert "calibration rig-a/box-a valve 1: tree kept" in printed
    doc = load_layered(out).document
    assert doc.subjects[KEY].state.tasks["task-a"]["level"] == 7
    kept = doc.machines["rig-a"].boxes["box-a"].valves[1].calibration
    assert kept is not None and kept.measured_at.month == 2

    # v2 moved on later: v2 wins that block
    subject["task_state"]["task-a"] = {"level": 9, "updated": "2026-04-01T10:00:00"}
    _write(v2 / "subjects" / f"{SUBJECT}.yaml", subject)
    _cli(v2, tmp_path, "--update", str(out))
    assert "task-a: v2 newer" in capsys.readouterr().out
    assert load_layered(out).document.subjects[KEY].state.tasks["task-a"] == {
        "level": 9,
        "updated": "2026-04-01T10:00:00",
    }
    # nothing changed: nothing rewritten
    _cli(v2, tmp_path, "--update", str(out))
    assert "0 written, 0 removed" in capsys.readouterr().out


def test_update_removes_stale_generated_files_and_keeps_hand_written_ones(
    v2: Path, tmp_path: Path
) -> None:
    from murineshiftwork.logic.migrate import carry

    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    stale = out / "tasks" / "gone.yaml"
    stale.write_text(f"{tree.GENERATED} from x\n---\nschema_version: 3\n")
    _cli(v2, tmp_path, "--update", str(out))
    assert not stale.exists()

    (out / "subjects" / "mine.yaml").write_text("schema_version: 3\n")
    plan = _plan(v2)
    with pytest.raises(tree.MigrationError, match="subjects/mine.yaml"):
        carry.update(out, plan, tree.render(plan), {})


def test_update_names_its_files_and_keeps_what_it_did_not_write(
    v2: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "v3"
    hosts = tmp_path / "v3.hosts"
    _cli(v2, tmp_path, "--write", str(out))
    meta = yaml.safe_load((out / ".msw" / "migrate.yaml").read_text())
    assert "setups/setup-a.yaml" in meta["files"]
    assert not any(rel.startswith("state/") for rel in meta["files"])
    assert set(meta["hosts"]) == {"rig-a.yaml"}
    capsys.readouterr()

    # a hand edit to a generated file, a key added to the host file by hand, a
    # migrate-owned host value changed, and a hand-written note under state/
    setup = out / "setups" / "setup-a.yaml"
    setup.write_text(setup.read_text() + "# edited\n")
    host = hosts / "rig-a.yaml"
    data = yaml.safe_load(host.read_text())
    data.setdefault("paths", {})["data"] = "/data/rig-a"
    data["machine"] = "rig-z"
    host.write_text(yaml.safe_dump(data))
    notes = out / "state" / "notes.yaml"
    notes.write_text("remember: refill\n")

    _cli(v2, tmp_path, "--update", str(out))
    printed = capsys.readouterr().out
    assert (
        "warning: setups/setup-a.yaml was edited since the last migrate; "
        "the update replaced it" in printed
    )
    assert "  wrote setups/setup-a.yaml" in printed
    assert "  kept state/notes.yaml (not written by migrate)" in printed
    assert notes.read_text() == "remember: refill\n"
    assert "these keys take migrate's value again: machine" in printed
    assert f"  kept in {host} (not written by migrate): paths.data" in printed
    data = yaml.safe_load(host.read_text())
    assert (data["paths"]["data"], data["machine"]) == ("/data/rig-a", "rig-a")

    # a second update changes nothing and warns about nothing
    _cli(v2, tmp_path, "--update", str(out))
    printed = capsys.readouterr().out
    assert "warning" not in printed
    assert "0 written, 0 removed" in printed
    assert "  wrote " not in printed


def test_update_needs_a_schema_3_tree(v2: Path, tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        _cli(v2, tmp_path, "--update", str(tmp_path / "nothing"))
    assert exc.value.code == 2
    assert "not a schema 3 tree" in capsys.readouterr().err


# --- a preset's own valve list; pinned expected values --------------------------------


def _valve_setup(v2: Path) -> tuple[dict, dict]:
    aliases = copy.deepcopy(ALIASES)
    aliases["tasks"]["flush-task"] = {
        "procedure": "flush",
        "keys": {
            "VALVES": {
                "status": "renamed",
                "to": "procedures.flush.settings.valves",
                "levels": "modes",
                "from": ["entities.box.valves"],
                "bind": {"rule": "box_valves"},
            },
        },
    }
    _write(
        v2 / "tasks" / "flush-task" / "task.yaml",
        {"default": {"VALVES": [1]}, "mode": {"seq": {"VALVES": [3, 1, 2]}}},
    )
    map_data = _map(
        procedures={
            "flush": {
                "requires": ["bpod", "box"],
                "from_task": "flush-task",
                "settings": {},
                "presets": {"seq": {"valves": [3, 1, 2]}},
            }
        },
    )
    box = map_data["machines"]["rig-a"]["boxes"]["box-a"]
    for n in (2, 3):
        box["ports"][n] = {"reward": {"modality": "liquid", "substance": "water"}}
    setup = yaml.safe_load((v2 / "setups" / "setup-a.yaml").read_text())
    setup["calibrations"]["bpod_valve"].update({"2": CAL["1"], "3": CAL["1"]})
    _write(v2 / "setups" / "setup-a.yaml", setup)
    return map_data, aliases


def test_a_preset_keeps_its_valve_order_and_no_preset_opens_every_valve(
    v2: Path, tmp_path: Path
) -> None:
    from murineshiftwork.config.frozen import thaw

    from murineshiftwork.logic.migrate.view import RunView, v2_task_settings

    map_data, aliases = _valve_setup(v2)
    plan = _plan(v2, map_data, aliases)
    assert plan.ok, plan.refusals
    assert any("default.VALVES = [1] not written" in n for n in plan.notes)
    out = tmp_path / "v3"
    tree.write(plan, tree.render(plan), out)
    packages = tmp_path / "packages"
    _write(packages / "flush-task" / "task.yaml", {"default": {"VALVES": [1]}})
    checker = eq.Equivalence(out, map_data, aliases, eq.find_task_dirs([packages]))

    def valves(mode: str) -> list:
        combo = {"setup": "setup-a", "subject": SUBJECT, "task": "flush-task"}
        run = checker.resolve_combo({**combo, "mode": mode})
        view = RunView(
            task="flush-task",
            settings=thaw(run.settings),
            requires=tuple(run.requires),
            uses=thaw(run.uses),
            devices=thaw(run.devices),
            boxes=thaw(run.boxes),
            host_paths={},
            procedure="flush",
        )
        return v2_task_settings(checker.table, view)["VALVES"]

    assert valves("seq") == [3, 1, 2]
    assert valves("") == [1, 2, 3]  # the package default's list is not carried


def test_values_pin_the_exact_difference(v2: Path, tmp_path: Path) -> None:
    entry = {"id": "pin", "keys": ["n_trials"], "values": [{"v2": 50, "v3": 10}]}
    checker = _checker(v2, tmp_path, _map(expected_differences=[entry]))
    combo = {"setup": "setup-a", "task": "task-a"}
    assert checker.match(combo, eq.Diff("n_trials", "changed", 50, 10)) == "pin"
    assert checker.match(combo, eq.Diff("n_trials", "changed", 50, 11)) is None
    assert checker.match(combo, eq.Diff("n_trials", "added", None, 10)) is None
    with pytest.raises(ValueError, match="values"):
        eq.check_rewrite({"id": "x", "values": [{"v2": 1}]})


def test_modes_limit_an_entry_to_those_modes(v2: Path, tmp_path: Path) -> None:
    entry = {"id": "pin", "keys": ["n_trials"], "modes": ["fast", "_no_mode"]}
    checker = _checker(v2, tmp_path, _map(expected_differences=[entry]))
    diff = eq.Diff("n_trials", "changed", 50, 10)
    combo = {"setup": "setup-a", "task": "task-a"}
    assert checker.match({**combo, "mode": "fast"}, diff) == "pin"
    assert checker.match({**combo, "mode": ""}, diff) == "pin"
    assert checker.match({**combo, "mode": "slow"}, diff) is None


def test_an_undeclared_flush_valve_is_a_bind_refusal(
    v2: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    checker = _checker(v2, tmp_path, _map())
    run = SimpleNamespace(
        settings={"procedures": {"flush": {"valves": [2, 1]}}},
        uses={"box": "box-1"},
        boxes={"box-1": {"valves": {1: {}}}},
        machine=SimpleNamespace(name="rig"),
        provenance={
            "/settings/procedures/flush/valves": SimpleNamespace(
                level="preset", origin="procedures/flush.yaml"
            )
        },
        procedure=SimpleNamespace(name="flush", preset="seq_fill"),
    )
    monkeypatch.setattr(checker, "skip_reason", lambda combo: None)
    monkeypatch.setattr(checker, "resolve_combo", lambda combo: run)
    status, diffs = checker.compare({"combination": COMBO})
    assert status == "ok"
    assert diffs == [
        eq.Diff(
            "BindError",
            "refused",
            v3="flush valves [2] are not on box box-1 of rig (preset seq_fill); "
            "the box declares [1]",
        )
    ]


# --- a package's level 0: task.v3.yaml ----------------------------------------------


def _package(root: Path, task: str, v2: dict | None, v3: str | None) -> Path:
    directory = root / task
    directory.mkdir(parents=True)
    if v2 is not None:
        _write(directory / "task.yaml", v2)
    if v3 is not None:
        (directory / "task.v3.yaml").write_text(v3, encoding="utf-8")
    return directory


LEVEL0_A = """schema_version: 3
tasks:
  task-a:
    version: 4
    requires: [bpod, box]
    settings:
      barcode: {bit_duration_s: 0.04}
      tasks:
        task-a: {n_trials: 60}
    modes:
      short:
        tasks:
          task-a: {n_trials: 12}
"""


def test_level_0_is_read_from_task_v3_yaml_not_task_yaml(tmp_path: Path) -> None:
    table = AliasTable(ALIASES)
    root = tmp_path / "packages"
    _package(root, "task-a", {"version": 1, "default": {"n_trials": 50}}, LEVEL0_A)
    _package(
        root, "task-b", None, "schema_version: 3\ntasks:\n  task-b: {version: 2}\n"
    )
    found = eq.find_task_dirs([root])
    assert found["task-a"].parent == found["task-b"].parent == root

    pkg = eq.load_package("task-a", found["task-a"], table, None)
    assert pkg.source == "task.v3.yaml" and pkg.problems == []
    assert pkg.settings == {
        "barcode": {"bit_duration_s": 0.04},
        "tasks": {"task-a": {"n_trials": 60}},
    }
    assert pkg.modes == {"short": {"tasks": {"task-a": {"n_trials": 12}}}}
    assert (pkg.version, pkg.requires) == (4, ["bpod", "box"])
    # the v2 keys handed to the task: values the level holds, the task's own
    # bound keys, requires; not the common bound keys (v2 code injects them)
    assert pkg.declares("n_trials", None)
    assert pkg.declares("barcode_bit_duration_ms", None)
    assert pkg.declares("BNC_SYNC", None)
    assert not pkg.declares("config_dir", None)
    assert not pkg.declares("valve_s_for_ul", None)
    assert pkg.declares("n_trials", "short") and not pkg.declares("window", "short")

    only_v3 = eq.load_package("task-b", found["task-b"], table, None)
    assert only_v3.found and only_v3.version == 2


def test_a_package_without_task_v3_yaml_keeps_its_task_yaml(tmp_path: Path) -> None:
    table = AliasTable(ALIASES)
    root = tmp_path / "packages"
    _package(root, "task-a", {"version": 1, "default": {"n_trials": 50}}, None)
    pkg = eq.load_package("task-a", eq.find_task_dirs([root])["task-a"], table, None)
    assert pkg.source == "task.yaml" and pkg.version == 1
    assert pkg.settings == {"tasks": {"task-a": {"n_trials": 50}}}


def test_a_level_0_without_the_tasks_block_is_a_problem(tmp_path: Path) -> None:
    table = AliasTable(ALIASES)
    root = tmp_path / "packages"
    directory = _package(root, "task-a", None, "schema_version: 3\ntasks: {}\n")
    pkg = eq.load_package("task-a", directory, table, None)
    assert pkg.problems == ["package task-a: task.v3.yaml: no tasks.task-a"]


@pytest.mark.parametrize("name", ["s002-m0002", "s002_m0002_a_b", "s002_0002"])
def test_a_subject_name_that_does_not_split_is_refused(v2: Path, name: str) -> None:
    path = v2 / "subjects" / f"{name}.yaml"
    path.write_text(yaml.safe_dump({"name": name}), encoding="utf-8")
    plan = _plan(v2)
    (line,) = [r for r in plan.refusals if name in r]
    assert line.startswith(f"subjects/{name}.yaml: ")
    assert "does not split by the subject_dir rule of namespace" in line


def test_two_names_of_one_subject_id_are_refused(v2: Path) -> None:
    _write(v2 / "subjects" / "s001_m0009.yaml", {"name": "s001_m0009"})
    plan = _plan(v2)
    assert any("subject id 's001' is also" in r for r in plan.refusals)


def test_update_moves_state_kept_under_the_v2_name(
    v2: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "v3"
    _cli(v2, tmp_path, "--write", str(out))
    # a tree migrated when subjects were keyed by their v2 name
    old = out / "state" / f"{SUBJECT}.yaml"
    data = _body(out / "state" / f"{KEY}.yaml")
    data["subjects"] = {SUBJECT: data["subjects"][KEY]}
    data["subjects"][SUBJECT]["state"]["tasks"]["task-a"] = {"level": 8}
    (out / "state" / f"{KEY}.yaml").unlink()
    old.write_text("# Written by msw\n" + yaml.safe_dump(data), encoding="utf-8")
    capsys.readouterr()
    _cli(v2, tmp_path, "--update", str(out))
    printed = capsys.readouterr().out
    assert (
        f"subject {KEY}: state of {SUBJECT} from state/{SUBJECT}.yaml moved" in printed
    )
    assert not old.exists()
    doc = load_layered(out).document
    assert doc.subjects[KEY].state.tasks["task-a"]["level"] == 8
