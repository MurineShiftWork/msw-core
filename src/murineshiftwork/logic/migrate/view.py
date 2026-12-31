"""Rebuild the v2 flat value of a key from a resolved schema 3 run.

The alias table read backwards: ``moved`` and ``renamed`` keys read their ``to`` path
and apply the inverse conversion; ``derived-at-bind`` keys follow their ``bind`` rule,
which computes what bind will compute from the entities the setup uses and the host
file. Where v2 computed a value with its own code (stage settings, camera groups,
valve open times), the rule feeds the schema 3 entities to that same v2 code, so the
comparison checks the entities, not a second implementation.

Bind rules (``bind: {rule: <name>, ...}`` in the alias table):

========================  ==========================================================
``host_path``             ``name``: a path of the host file (``config``)
``port``                  ``role``: the device's ``port``, or its by-path device node;
                          ``unfilled``: the v2 value when the setup has no such device
``device_field``          ``role``, ``field``, ``default``; ``unfilled`` as above
``stage_controller``      the stage device as the v2 stage controller settings
``valve_callable``        ``"<callable>"`` when the box has calibrated valves
``valve_samples``         open time for 1, 2 and 5 ul per calibrated valve
``acq_type``              the acquisition type from the task package's session type
``task_version``          the task package's version
``camera_groups``         the v2 camera groups of the run, narrowed by the record
                          settings
``camera_config_file``    the ensemble file of the first recording RCE group
``box_function``          ``table`` (``bnc``, ``pulsepal``), ``function``, ``default``:
                          the channel the box assigns that function
``lick_sensor``           ``side``, ``default``: the box's lick sensor event
``reward_substance``      the substance of the box's reward ports
``box_valves``            the box's valve numbers, ascending
========================  ==========================================================

A ``moved`` or ``renamed`` entry may name a ``bind`` rule too: it gives the value when
no level sets the key (``VALVE_NUMBERS``: a preset's own valve list, in its order, or
every valve the box declares).

A rule returns :data:`ABSENT` when v2 had no such key for the run.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import PurePosixPath
from typing import Any

from murineshiftwork.logic.migrate.aliases import Alias


class _Absent:
    def __repr__(self) -> str:
        return "<absent>"


ABSENT: Any = _Absent()
"""The key does not exist (in v2 for the run, or in the schema 3 run)."""

BY_PATH = "/dev/serial/by-path/"
VALVE_SAMPLE_UL = (1.0, 2.0, 5.0)
#: task settings ``msw run`` injects itself, besides the ones
#: :func:`v2_task_settings` builds (``cli/evaluate.py``: the run's extra injections
#: and the valve callable)
RUNTIME_KEYS: frozenset[str] = frozenset(
    {
        "calibration_file_liquid",
        "calibration_file_sound",
        "calibration_file_stage",
        "serial_port_stage",
        "serial_port_pulsepal",
        "serial_port_scale",
        "scale_type",
        "scale_baudrate",
        "scale_protocol",
        "settings.stage",
        "config_dir",
        "valve_s_for_ul",
    }
)

CONFIG_DIR = "<config_dir>"
OUT_PATH = "<out_path>"


@dataclass
class RunView:
    """What a bind rule reads: the resolved run (thawed), host paths, package facts."""

    task: str
    settings: Mapping[str, Any]
    requires: tuple[str, ...]
    uses: Mapping[str, str]
    devices: Mapping[str, Any]
    boxes: Mapping[str, Any]
    host_paths: Mapping[str, str]
    package: Mapping[str, Any] = field(default_factory=dict)
    procedure: str | None = None

    def entity(self, role: str) -> Mapping[str, Any] | None:
        name = self.uses.get(role)
        if name is None:
            return None
        if role == "box":
            return self.boxes.get(name)
        return self.devices.get(name)

    @property
    def box(self) -> Mapping[str, Any]:
        return self.entity("box") or {}


def get(data: Any, parts: list[str]) -> Any:
    """Return the value at ``parts`` or :data:`ABSENT`; integer keys match digits."""
    for part in parts:
        if isinstance(data, Mapping):
            if part in data:
                data = data[part]
            elif part.isdigit() and int(part) in data:
                data = data[int(part)]
            else:
                return ABSENT
        elif (
            isinstance(data, list | tuple) and part.isdigit() and int(part) < len(data)
        ):
            data = data[int(part)]
        else:
            return ABSENT
    return data


def expand(value: Any, paths: Mapping[str, str]) -> Any:
    """Expand ``${paths.<name>}`` in strings, as bind does on the executing host."""
    if isinstance(value, str):
        for name, path in paths.items():
            value = value.replace("${paths." + name + "}", str(path))
        return value
    if isinstance(value, Mapping):
        return {k: expand(v, paths) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [expand(v, paths) for v in value]
    return value


def target_path(alias: Alias, view: RunView) -> tuple[str, list[str]] | None:
    """Return where in the run an alias's ``to`` lands: (section, parts)."""
    if alias.to is None:
        return None
    parts = alias.to.split(".")
    if parts[0] == "procedures":
        return "settings", ["procedures", parts[1], *parts[3:]]
    return parts[0], parts[1:]


def read_v3(alias: Alias, view: RunView) -> Any:
    """Return the schema 3 value an alias's ``to`` names, or :data:`ABSENT`."""
    where = target_path(alias, view)
    if where is None:
        return ABSENT
    section, parts = where
    if section == "settings":
        return get(view.settings, parts)
    if section == "task" and parts == ["requires"]:
        # v2 listed devices; the box is a schema 3 role, not a device
        return [r for r in view.requires if r != "box"]
    return ABSENT


def v2_value(alias: Alias, rest: str, view: RunView) -> Any:
    """Return the v2 value of a key from the run, or :data:`ABSENT`."""
    if alias.status == "derived-at-bind":
        rule = alias.bind.get("rule")
        if rule not in RULES:
            raise ValueError(f"{alias.key}: no bind rule (bind.rule {rule!r})")
        value = RULES[rule](alias.bind, view)
    elif alias.status in ("moved", "renamed"):
        value = read_v3(alias, view)
        if value is not ABSENT:
            value = alias.to_v2(value)
        elif alias.bind.get("rule") in RULES:
            # no value set at any level: the bind rule gives it (a flush without
            # a preset's valve list opens every valve of the box)
            value = RULES[alias.bind["rule"]](alias.bind, view)
        else:
            value = alias.raw.get("default", ABSENT)
    else:
        return ABSENT
    if rest and value is not ABSENT:
        value = get(value, rest.split("."))
    return value


# ------------------------------------------------------------------ rules


def _host_path(bind: Mapping, view: RunView) -> Any:
    return view.host_paths.get(bind["name"], ABSENT)


def _unfilled(bind: Mapping) -> Any:
    return bind.get("unfilled", ABSENT)


def _port(bind: Mapping, view: RunView) -> Any:
    dev = view.entity(bind["role"])
    if dev is None:
        return _unfilled(bind)
    if dev.get("port"):
        return dev["port"]
    if dev.get("port_by_path"):
        return BY_PATH + dev["port_by_path"]
    return _unfilled(bind)


def _device_field(bind: Mapping, view: RunView) -> Any:
    dev = view.entity(bind["role"])
    if dev is None:
        return _unfilled(bind)
    value = dev.get(bind["field"])
    if value is None:
        return bind.get("default", ABSENT)
    return value


def _stage_controller(bind: Mapping, view: RunView) -> Any:
    from murineshiftwork.cli.evaluate import _stage_device_to_controller_config
    from murineshiftwork.logic.config.models import StageTowerDevice

    dev = view.entity("stage")
    if dev is None:
        return {}
    fields = {k: v for k, v in dev.items() if k in StageTowerDevice.model_fields}
    return _json(_stage_device_to_controller_config(StageTowerDevice(**fields)))


def _calibrated(view: RunView) -> dict[str, Any]:
    return {
        str(n): v["calibration"]
        for n, v in (view.box.get("valves") or {}).items()
        if (v or {}).get("calibration")
    }


def _valve_callable(bind: Mapping, view: RunView) -> Any:
    return "<callable>" if view.entity("box") is not None else ABSENT


def _valve_samples(bind: Mapping, view: RunView) -> Any:
    cals = _calibrated(view)
    key = tuple(
        (
            n,
            tuple((p["open_s"], p["volume_ul"]) for p in c["points"]),
            c.get("fit", {}).get("model", "exponential"),
        )
        for n, c in sorted(cals.items())
    )
    return dict(_samples(key))


@cache
def _samples(key: tuple) -> tuple[tuple[str, Any], ...]:
    from murineshiftwork.logic.config._defaults import _FALLBACK_VALVE_CALIBRATION
    from murineshiftwork.logic.config.models import ValveCalibration

    fits: dict[str, Callable[[float], float]] = {}
    for number, points, model in key:
        cal = ValveCalibration(points=[list(p) for p in points], fit_model=model)
        fits[number] = cal.s_for_ul
    if not fits:
        fits["1"] = _FALLBACK_VALVE_CALIBRATION.s_for_ul
    out: list[tuple[str, Any]] = []
    for port in sorted(fits):
        for volume in VALVE_SAMPLE_UL:
            try:
                value: Any = round(float(fits[port](volume)), 6)
            except Exception as exc:
                value = f"<{type(exc).__name__}>"
            out.append((f"{port}@{volume}", value))
    return tuple(out)


def _acq_type(bind: Mapping, view: RunView) -> Any:
    from murineshiftwork.namespace.paths import _KNOWN_ACQ_TYPES

    declared = view.package.get("session_type")
    return declared if declared in _KNOWN_ACQ_TYPES else "msw"


def _task_version(bind: Mapping, view: RunView) -> Any:
    return view.package.get("version") or None


def v2_camera_groups(view: RunView, *, inline: bool = False) -> list[Any]:
    """The schema 3 cameras device of the run as v2 camera groups.

    A group's config file is inlined (``{file, content_sha256, content}``) when its
    backend's claim is installed. ``inline`` keeps it so: a run hands the backend
    the content it resolved and hashed, never a path read again from disk (a run
    from a bundle or from ``-f`` files has no tree to read it from). Otherwise the
    group names the file, as v2 did (the equivalence view).
    """
    from murineshiftwork.config.frozen import thaw

    from murineshiftwork.logic.config.models import CameraGroup

    dev = view.entity("cameras") or {}
    groups = []
    for group in dev.get("groups") or []:
        settings = dict(group.get("settings") or {})
        inlined = settings.get("config")
        if isinstance(inlined, Mapping) and "file" in inlined:
            settings["config"] = inlined["file"]
        settings = expand(settings, view.host_paths)
        if inline and isinstance(inlined, Mapping) and "file" in inlined:
            settings["config"] = thaw(inlined)  # its content as written, unexpanded
        spec = {k: v for k, v in group.items() if k != "settings"}
        groups.append(CameraGroup(**spec, settings=settings))
    return groups


def v2_task_settings(
    table: Any, view: RunView, present: Callable[[str, Alias], bool] | None = None
) -> dict[str, Any]:
    """The v2 task settings of the run: every key of the task's alias table that has
    a value, read backwards through the table as :func:`v2_value` reads one.

    ``settings.*`` keys are flat (v2 injected them under the dotted name); any other
    dotted key is a path into nested settings. Keys of the run (``run.*``) are not
    task settings.
    """
    out: dict[str, Any] = {}
    entries = table.entries(view.task)
    for key in sorted(entries, key=lambda k: k.count(".")):
        alias = entries[key]
        if key.startswith("run.") or alias.status == "dropped":
            continue
        if present is not None and not present(key, alias):
            continue
        value = v2_value(alias, "", view)
        if value is ABSENT:
            continue
        if key.startswith("settings."):
            out[key] = value
            continue
        node = out
        parts = key.split(".")
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = value
    return out


def _camera_args(view: RunView) -> tuple[dict, dict]:
    """Run the v2 camera resolution on the schema 3 cameras device."""
    from types import SimpleNamespace

    from murineshiftwork.cli.evaluate import (
        _resolve_camera_failure,
        _resolve_camera_groups,
        _resolve_record_cameras,
    )

    groups = v2_camera_groups(view)
    record = get(view.settings, ["cameras", "record"])
    patched: dict[str, Any] = {}
    if isinstance(record, Mapping):
        if "video" in record:
            patched["record_video"] = record["video"]
        if "cameras" in record:
            patched["record_cameras"] = list(record["cameras"])
    failure = get(view.settings, ["cameras", "failure"])
    args: dict[str, Any] = {
        "config_dir": CONFIG_DIR,
        "out_path": OUT_PATH,
        "config_file_camera": "",
        "camera_failure": "" if failure is ABSENT else failure,
        "task": view.task,
        "settings.task.provenance": {},
    }
    setup = SimpleNamespace(cameras=groups, camera_failure="raise")
    _resolve_camera_groups(args, setup)
    _resolve_camera_failure(args, setup)
    _resolve_record_cameras(args, patched)
    return args, patched


def _camera_groups(bind: Mapping, view: RunView) -> Any:
    args, _ = _camera_args(view)
    return _json(args.get("camera_groups") or [])


def _camera_config_file(bind: Mapping, view: RunView) -> Any:
    args, _ = _camera_args(view)
    return _json(args.get("config_file_camera") or "")


def _box_function(bind: Mapping, view: RunView) -> Any:
    table = view.box.get(bind["table"]) or {}
    for channel, function in sorted(table.items(), key=lambda kv: int(kv[0])):
        if function == bind["function"]:
            return int(channel)
    return bind.get("default", ABSENT)


def _lick_sensor(bind: Mapping, view: RunView) -> Any:
    return (view.box.get("lick_sensors") or {}).get(
        bind["side"], bind.get("default", ABSENT)
    )


def _reward_substance(bind: Mapping, view: RunView) -> Any:
    for _, port in sorted(
        (view.box.get("ports") or {}).items(), key=lambda kv: int(kv[0])
    ):
        reward = (port or {}).get("reward")
        if reward:
            return reward.get("substance")
    return ABSENT


def _box_valves(bind: Mapping, view: RunView) -> Any:
    return sorted(int(n) for n in (view.box.get("valves") or {}))


RULES: dict[str, Callable[[Mapping, RunView], Any]] = {
    "host_path": _host_path,
    "port": _port,
    "device_field": _device_field,
    "stage_controller": _stage_controller,
    "valve_callable": _valve_callable,
    "valve_samples": _valve_samples,
    "acq_type": _acq_type,
    "task_version": _task_version,
    "camera_groups": _camera_groups,
    "camera_config_file": _camera_config_file,
    "box_function": _box_function,
    "lick_sensor": _lick_sensor,
    "reward_substance": _reward_substance,
    "box_valves": _box_valves,
}
"""Bind rules by name."""


def _json(value: Any) -> Any:
    """Plain JSON data, with config-dir paths written with ``/`` as the baseline does."""
    from pydantic import BaseModel

    if isinstance(value, BaseModel):
        return _json(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json(v) for v in value]
    if isinstance(value, str) and (CONFIG_DIR in value or OUT_PATH in value):
        return str(PurePosixPath(*value.replace("\\", "/").split("/")))
    return value
