"""Build a schema 3 config tree from a v2 tree, a migration map and the alias table.

The v2 tree is the directory a v2 run reads (``setups/``, ``subjects/``,
``tasks/<task>/task.yaml``, the referenced ``device_configs/``). The result is a
:class:`Plan`: the files to write, the files to copy, the host-file entries, notes, and
refusals. A plan with refusals is never written.

Where each v2 file lands:

- **Setups** split into the map's machines (devices and boxes; each calibrated valve
  is declared in the box) and ``setups/<s>.yaml`` (machine, ``uses``, settings). The
  valve calibrations, copied from the v2 file the map names, go to
  ``state/machines.<m>.yaml``, where calibration runs write theirs: one home for a
  calibration. A setup's ``task_overrides.<t>`` become setup settings key by key through
  the alias table: task keys under ``tasks.<t>``, shared keys (barcode, cameras, sound)
  under ``by_task.<t>``, so each still reaches only the task v2 gave it to. Values the
  map's ``setups.<s>.settings`` gives win, and a shared key the map sets there is not
  written per task (the map made it the setup's, for every task).
- **Task overlays** become ``tasks/<t>.yaml`` (settings and modes), plus the map's role
  maps. Tasks that become procedures go to ``procedures/<p>.yaml`` from the map.
- **Subjects** are keyed by their subject id: a v2 name is the subject's folder name,
  and the ``subject_dir`` rule of the namespace in use splits it into the key and the
  identity fields the namespace declares, then must build the v2 name back from them.
  A name that does not split is refused. Each becomes ``subjects/<subject_id>.yaml``
  (identity, settings) and, when it holds task state, ``state/<subject_id>.yaml``:
  the file runs write the subject's state to afterwards, loaded after ``subjects/``.
  The subject's ``id`` is still derived from the v2 name, so it does not change.
- **Host values** (executable paths, service addresses, camera agent addresses) go to
  one host file per machine, written to a folder outside the tree
  (:func:`render_hosts`); they are never written into the tree. A camera ensemble
  file is written without its agents' ``api_url``, the preview stream's ``host`` and
  ``port`` and any ``api_token``; each agent's address goes to the host file of every
  machine whose cameras reference the file (``services.camera_agents.<agent>.url``).
  What a host file still lacks (the data path, a service address, where a secret
  comes from) is listed per machine (:attr:`Plan.host_todo`) and at the file's end.

Refusals, each naming the file and key:

- a v2 key the alias table does not cover;
- a shared key that two tasks of one subject set to different values (a subject has
  no ``by_task``);
- a site task barcode the map lists under ``barcode_relocations`` without a
  ``resolution``;
- a map entry that no longer matches the v2 files (a port, a calibration source, a
  procedure value), a v2 setup the map does not place, hooks without a plugin name;
- a v2 file key migrate does not carry (:data:`FILE_KEYS`), and a device key the map's
  device neither copies nor states, each with its file and line;
- a dirty source checkout.

Ids are derived from the kind and name, so regenerating the tree from the same v2
files gives the same ids.
"""

from __future__ import annotations

import copy
import hashlib
import posixpath
import re
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from murineshiftwork.logic.calibration.stored_fit import fit_record
from murineshiftwork.logic.migrate.aliases import Alias, AliasTable

SCHEMA_VERSION = 3
"""The ``schema_version`` migrate writes into each file: 3, which reads as 3.0."""
WRITTEN_SCHEMA = "3.0"
"""The config schema version of the files migrate writes, as ``.msw/migrate.yaml``
records it."""
SCOPABLE = ("barcode", "cameras", "sound")
"""Shared keys a setup can set for one task (``by_task.<t>``)."""
CAMERAS = "cameras"
_CONFIG_VAR = "${paths.config}/"
_ID_PREFIX = {
    "machine": "mch",
    "setup": "stp",
    "box": "box",
    "device": "dev",
    "subject": "sub",
}
_SELECTOR = re.compile(r"^(?P<key>[^\[]+)\[(?P<field>[^=\]]+)=(?P<value>[^\]]*)\]$")

FILE_KEYS: dict[str, tuple[str, ...]] = {
    "setup": (
        "name",
        "devices",
        "calibrations.bpod_valve",
        "calibrations.stale_days",
        "calibrations.fit_model",
        "cameras",
        "camera_failure",
        "hooks",
        "open_ephys_url",
        "task_overrides",
    ),
    "subject": (
        "name",
        "schema_version",
        "registered",
        "project",
        "experiment",
        "comment",
        "aliases",
        "task_overrides",
        "task_state",
    ),
    "task_file": ("default", "mode"),
}
"""The keys of each v2 file kind migrate reads; a key below one listed is carried with
it. Any other key is refused, so nothing is dropped without a word."""
DEVICE_KEYS = frozenset({"type", "port", "port_by_path"})
"""v2 device keys migrate checks against the map's device; any other key must be one
the map's device copies (``copy:``) or states with the same value."""


class MigrationError(ValueError):
    """The inputs cannot be read at all (missing files, malformed map)."""


@dataclass
class Plan:
    """What a migration writes, and why it may not.

    Attributes:
        files: relative path to the fragment written there.
        copies: relative path to the v2 file copied there (referenced files).
        host: machine name to the content of its host file.
        host_todo: machine name to what its host file still needs by hand.
        subjects: v2 subject name to its schema 3 key (the subject id).
        rewritten: relative path to the text of a referenced file migrate rewrites
            (a camera ensemble without its endpoints).
        notes: what changed in meaning, one line each.
        refusals: what blocks writing, one line each.
        source: revision and dirty state of the v2 checkout, when it is one.
    """

    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    copies: dict[str, Path] = field(default_factory=dict)
    host: dict[str, dict[str, Any]] = field(default_factory=dict)
    host_todo: dict[str, list[str]] = field(default_factory=dict)
    rewritten: dict[str, str] = field(default_factory=dict)
    subjects: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    source: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.refusals


def entity_id(kind: str, name: str) -> str:
    """Return the id of an entity, derived from its kind and qualified name."""
    digest = hashlib.sha256(f"msw-migrate:{kind}:{name}".encode()).hexdigest()
    return f"{_ID_PREFIX[kind]}-{digest[:12]}"


def read_yaml(path: Path) -> Any:
    """Read a v2 file the way the v2 chain reads it."""
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def split_path(path: str) -> list[str]:
    return [p for p in path.split(".") if p]


def get_path(data: Any, parts: list[str]) -> Any:
    """Return the value at ``parts``; raise ``KeyError`` when it is absent."""
    for part in parts:
        if isinstance(data, Mapping):
            if part in data:
                data = data[part]
            elif part.isdigit() and int(part) in data:
                data = data[int(part)]
            else:
                raise KeyError(part)
        else:
            raise KeyError(part)
    return data


def set_path(target: dict, parts: list[str], value: Any, merge: bool = False) -> None:
    """Set ``value`` at ``parts`` in ``target``, creating mappings on the way."""
    node = target
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = node[part] = {}
        node = nxt
    leaf = parts[-1]
    if merge and isinstance(value, Mapping) and isinstance(node.get(leaf), dict):
        node[leaf].update(copy.deepcopy(dict(value)))
    else:
        node[leaf] = copy.deepcopy(value)


def deep_merge(base: dict, over: Mapping) -> dict:
    """Merge ``over`` into a copy of ``base``; mappings merge, anything else replaces."""
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def leaves(data: Any, prefix: tuple[str, ...] = ()) -> Iterator[tuple[tuple, Any]]:
    """Yield (path, value) for every leaf; an empty mapping is a leaf."""
    if isinstance(data, Mapping) and data:
        for key, value in data.items():
            yield from leaves(value, (*prefix, str(key)))
    elif prefix:
        yield prefix, data


def read_pointer(root: Path, pointer: str) -> Any:
    """Return the v2 value a map pointer names: ``<file> <dotted path>``.

    A path segment may select a list item by a field: ``cameras[name=flir].units``.
    Anything after the first two words is a comment.
    """
    words = str(pointer).split()
    if len(words) < 2:
        raise MigrationError(f"pointer {pointer!r} is not '<file> <path>'")
    path = root / words[0]
    if not path.is_file():
        raise MigrationError(f"pointer {pointer!r}: {words[0]} not found")
    data = read_yaml(path)
    for part in split_path(words[1]):
        match = _SELECTOR.match(part)
        try:
            if match:
                items = get_path(data, [match["key"]])
                data = next(
                    item
                    for item in items or []
                    if str(item.get(match["field"])) == match["value"]
                )
            else:
                data = get_path(data, [part])
        except (KeyError, StopIteration, AttributeError, TypeError):
            raise MigrationError(f"pointer {pointer!r}: {part!r} not found") from None
    return data


@dataclass
class Converted:
    """A v2 settings block in schema 3 form, split by destination."""

    settings: dict[str, Any] = field(default_factory=dict)
    procedure: dict[str, Any] = field(default_factory=dict)
    task_meta: dict[str, Any] = field(default_factory=dict)
    derived: dict[str, tuple[Alias, Any]] = field(default_factory=dict)
    dropped: dict[str, Alias] = field(default_factory=dict)
    shared: dict[str, Any] = field(default_factory=dict)
    unaliased: list[str] = field(default_factory=list)


def convert_block(
    table: AliasTable, task: str, block: Mapping | None, mode: bool = False
) -> Converted:
    """Convert one v2 flat settings block of ``task`` through the alias table.

    A node is converted as a whole when the table names it and names nothing below
    it (or it is not a mapping); otherwise its children are converted one by one.
    ``mode`` says the block is a mode (a procedure's preset): an entry with
    ``levels: modes`` is carried from a mode only, and left to its bind rule at the
    default level.
    """
    out = Converted()

    def emit(alias: Alias, key: str, value: Any) -> None:
        if alias.status == "dropped":
            out.dropped[key] = alias
            return
        if alias.status == "derived-at-bind" or (
            alias.raw.get("levels") == "modes" and not mode
        ):
            out.derived[key] = (alias, value)
            return
        assert alias.to is not None
        parts = split_path(alias.to)
        conv = alias.conversion
        v3 = alias.to_v3(value)
        merge = bool(conv and conv.merge)
        if parts[0] == "settings":
            set_path(out.settings, parts[1:], v3, merge)
            if parts[1] != "tasks":
                out.shared[".".join(parts[1:])] = v3
        elif parts[0] == "procedures":
            set_path(out.procedure, parts[3:], v3, merge)
        elif parts[0] == "task":
            set_path(out.task_meta, parts[1:], v3, merge)
        else:
            out.derived[key] = (alias, value)

    def walk(node: Any, path: list[str]) -> None:
        key = ".".join(path)
        alias = table.lookup(task, key) if path else None
        is_map = isinstance(node, Mapping)
        if alias is not None and (
            not is_map or not node or not table.has_deeper(task, key)
        ):
            emit(alias, key, node)
        elif is_map and node:
            for k, v in node.items():
                walk(v, [*path, str(k)])
        elif path:
            out.unaliased.append(key)

    walk(dict(block or {}), [])
    return out


class Migrator:
    """Builds a :class:`Plan` from a v2 tree, the map and the alias table."""

    def __init__(
        self,
        v2_root: Path,
        map_data: Mapping,
        table: AliasTable,
        extra_subjects: list[Path] | None = None,
        namespace: str = "msw",
    ):
        from murineshiftwork.namespace import NamespaceError, builtin_namespace

        self.root = Path(v2_root)
        self.extra_subjects = [Path(p) for p in extra_subjects or []]
        try:
            self.namespace = builtin_namespace(namespace)
        except NamespaceError as exc:
            raise MigrationError(f"--namespace: {exc}") from None
        self.namespace_ref = namespace
        self.map = map_data
        self.table = table
        self.plan = Plan()
        excluded = map_data.get("excluded") or {}
        self.excluded_setups = set(excluded.get("setups") or [])
        self.excluded_machines = set(excluded.get("machines") or [])
        self.excluded_subjects = set(excluded.get("subjects") or [])
        self.machines: dict[str, dict[str, Any]] = {}
        self.setups: dict[str, dict[str, Any]] = {}
        self.site_tasks: dict[str, dict[str, Any]] = {}
        tz = map_data.get("calibration_timezone")
        self.tz = ZoneInfo(tz) if tz else None

    def refuse(self, message: str) -> None:
        self.plan.refusals.append(message)

    def note(self, message: str) -> None:
        self.plan.notes.append(message)

    # ---------------------------------------------------------------- v2 files

    def v2_files(self, kind: str) -> dict[str, Path]:
        directory = self.root / kind
        if not directory.is_dir():
            return {}
        return {p.stem: p for p in sorted(directory.glob("*.yaml"))}

    def v2_task_overlays(self) -> dict[str, dict]:
        directory = self.root / "tasks"
        out: dict[str, dict] = {}
        if directory.is_dir():
            for path in sorted(directory.glob("*/task.yaml")):
                out[path.parent.name] = read_yaml(path) or {}
        return out

    # ---------------------------------------------------------------- machines

    def build_machines(self) -> None:
        for name, spec in (self.map.get("machines") or {}).items():
            if name in self.excluded_machines:
                continue
            spec = spec or {}
            # every machine names the namespace its runs use: no run defaults one
            machine: dict[str, Any] = {
                "id": entity_id("machine", name),
                "namespace": self.namespace_ref,
            }
            if spec.get("os"):
                machine["os"] = spec["os"]
            if spec.get("settings"):
                machine["settings"] = copy.deepcopy(spec["settings"])
            host: dict[str, Any] = {"machine": name}
            for key, path_spec in (spec.get("paths") or {}).items():
                value = self._host_value(name, f"paths.{key}", path_spec)
                if value is not None:
                    host.setdefault("paths", {})[key] = value
            services: dict[str, Any] = {}
            for svc, svc_spec in (spec.get("services") or {}).items():
                services[svc] = {}
                for key, value in (svc_spec or {}).items():
                    if isinstance(value, Mapping) and set(value) == {"secret"}:
                        # which secret a service sends is the host's choice, as is
                        # where it sends it: the config only declares the service
                        host.setdefault("services", {}).setdefault(svc, {})[key] = dict(
                            value
                        )
                        continue
                    got = self._host_value(name, f"services.{svc}.{key}", value)
                    if got not in (None, ""):
                        host.setdefault("services", {}).setdefault(svc, {})[key] = got
            if services:
                machine["services"] = services
            devices = {}
            for dev_name, dev in (spec.get("devices") or {}).items():
                built = self.build_device(name, dev_name, dev or {})
                if built is not None:
                    devices[dev_name] = built
            machine["devices"] = devices
            boxes = {}
            for box_name, box in (spec.get("boxes") or {}).items():
                boxes[box_name] = self.build_box(name, box_name, box or {}, machine)
            machine["boxes"] = boxes
            self.machines[name] = machine
            self.plan.host[name] = host

    def _host_value(self, machine: str, where: str, spec: Any) -> Any:
        """A host-file value: copied from the v2 file the map names, never into the tree."""
        if isinstance(spec, Mapping) and "from" in spec:
            try:
                return read_pointer(self.root, spec["from"])
            except MigrationError as exc:
                self.refuse(f"machines.{machine}.{where}: {exc}")
                return None
        return spec

    def build_device(self, machine: str, name: str, spec: Mapping) -> dict | None:
        where = f"machines.{machine}.devices.{name}"
        out: dict[str, Any] = {"id": entity_id("device", f"{machine}/{name}")}
        if spec.get("type") == CAMERAS:
            out.update(self.build_cameras(where, spec))
            return out
        skip = {"from", "copy"}
        for key, value in spec.items():
            if key not in skip:
                out[key] = copy.deepcopy(value)
        if "copy" in spec:
            try:
                block = dict(read_pointer(self.root, spec["copy"]) or {})
            except MigrationError as exc:
                self.refuse(f"{where}: {exc}")
                return out
            self._check_port(where, spec, block)
            for key, value in block.items():
                if key not in ("type", "port", "port_by_path") and key not in out:
                    out[key] = copy.deepcopy(value)
        elif "from" in spec:
            try:
                block = read_pointer(self.root, spec["from"])
            except MigrationError as exc:
                self.refuse(f"{where}: {exc}")
                return out
            self._check_port(where, spec, block or {})
        return out

    def _check_port(self, where: str, spec: Mapping, v2: Mapping) -> None:
        for key in ("port", "port_by_path"):
            if key in spec and (v2.get(key) or None) != (spec.get(key) or None):
                self.refuse(
                    f"{where}: the map says {key} {spec.get(key)!r}, the v2 file "
                    f"{v2.get(key)!r}; update the map"
                )

    def build_cameras(self, where: str, spec: Mapping) -> dict:
        """A cameras device: one group per v2 camera group.

        A backend's config file stays a reference in that group's ``settings``; the
        backend's claim declares it as a file field, inlined at resolve.
        """
        backend = spec.get("backend", "rce")
        group: dict[str, Any] = {
            "name": spec.get("group") or backend,
            "backend": backend,
        }
        if spec.get("role"):
            group["role"] = spec["role"]
        out: dict[str, Any] = {"type": CAMERAS}
        settings = dict(spec.get(backend) or {})
        if "config" in settings:
            ref = str(settings.pop("config"))
            if ref.startswith(_CONFIG_VAR):
                ref = ref[len(_CONFIG_VAR) :]
            if "$" in ref:
                self.refuse(
                    f"{where}: camera config {ref!r} must be relative to the tree"
                )
            settings["config"] = ref
            if not (self.root / ref).is_file():
                self.refuse(f"{where}: camera config {ref!r} not in the v2 tree")
            else:
                self.plan.copies[ref] = self.root / ref
        group["settings"] = settings
        units: Any = spec.get("units") or []
        if "copy_units" in spec:
            try:
                units = read_pointer(self.root, spec["copy_units"]) or []
            except MigrationError as exc:
                self.refuse(f"{where}: {exc}")
                units = []
        if isinstance(units, Mapping):
            units = [{"name": k, **dict(v or {})} for k, v in units.items()]
        group["units"] = copy.deepcopy(list(units))
        out["groups"] = [group]
        return out

    def build_box(self, machine: str, name: str, spec: Mapping, mach: dict) -> dict:
        where = f"machines.{machine}.boxes.{name}"
        box: dict[str, Any] = {"id": entity_id("box", f"{machine}/{name}")}
        ports: dict[int, Any] = {}
        for number, line in (spec.get("ports") or {}).items():
            line = dict(line or {})
            if "reward" in line:
                ports[int(number)] = {"reward": copy.deepcopy(line["reward"])}
            other = sorted(set(line) - {"reward"})
            if other:
                self.note(
                    f"{where}.ports.{number}: {other} not written (a port holds only "
                    "its reward line in schema 3)"
                )
        box["ports"] = ports
        if "copy_valves" in spec:
            box["valves"] = self.build_valves(where, spec, ports, mach)
        for key in ("bnc", "lick_sensors"):
            if spec.get(key):
                box[key] = copy.deepcopy(dict(spec[key]))
        pulsepal = spec.get("pulsepal") or {}
        if pulsepal:
            outputs = pulsepal.get("outputs", pulsepal)
            box["pulsepal"] = copy.deepcopy(dict(outputs))
            if pulsepal.get("triggers"):
                self.note(
                    f"{where}.pulsepal.triggers not written (a box holds PulsePal "
                    "outputs only in schema 3)"
                )
        for key in ("procedures",):
            if spec.get(key):
                self.note(f"{where}.{key} goes to the procedure files")
        return box

    def build_valves(
        self, where: str, spec: Mapping, ports: Mapping, mach: dict
    ) -> dict:
        try:
            v2 = dict(read_pointer(self.root, spec["copy_valves"]) or {})
        except MigrationError as exc:
            self.refuse(f"{where}: {exc}")
            return {}
        policy = (mach.get("settings") or {}).get("calibration_policy") or {}
        fit_model = policy.get("fit_model", "exponential")
        note = spec.get("calibration_note")
        valves: dict[int, Any] = {}
        for number, cal in sorted(v2.items(), key=lambda kv: int(kv[0])):
            n = int(number)
            cal = dict(cal or {})
            line = (ports.get(n) or {}).get("reward")
            if line is None:
                self.refuse(
                    f"{where}: valve {n} has a calibration but port {n} no reward "
                    "line, so its substance is unknown"
                )
                continue
            if cal.get("fit_model", fit_model) != fit_model:
                self.refuse(
                    f"{where}: valve {n} fit model {cal['fit_model']!r} differs "
                    f"from the machine's {fit_model!r}"
                )
            measured = self._aware(where, n, cal.get("updated"))
            if measured is None:
                continue
            record: dict[str, Any] = {
                "substance": line["substance"],
                "measured_at": measured,
                "points": [
                    {"open_s": float(p[0]), "volume_ul": float(p[1])}
                    for p in cal.get("points") or []
                ],
                "fit": {"model": fit_model},
                "provenance": {"source": "migrated"},
            }
            pairs = [[p["open_s"], p["volume_ul"]] for p in record["points"]]
            try:
                record["fit"] = fit_record(pairs, fit_model)
            except ValueError as exc:
                self.note(
                    f"{where}: valve {n}: no fit stored, the points do not fit: {exc}"
                )
            if note:
                record["provenance"]["note"] = " ".join(str(note).split())
            valves[n] = {"calibration": record}
        return valves

    def _aware(self, where: str, valve: int, value: Any) -> str | None:
        if not value:
            self.refuse(f"{where}: valve {valve} calibration has no date")
            return None
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            if self.tz is None:
                self.refuse(
                    f"{where}: valve {valve} calibration date has no time zone; "
                    "set calibration_timezone in the map"
                )
                return None
            stamp = stamp.replace(tzinfo=self.tz)
        return stamp.isoformat()

    # ---------------------------------------------------------------- settings

    def convert_entity_overrides(
        self,
        where: str,
        overrides: Mapping | None,
        decided: Mapping | None = None,
        scope_by_task: bool = False,
    ) -> dict[str, Any]:
        """Per-task v2 overrides of one setup or subject as one settings block.

        Task keys go under ``tasks.<t>``. With ``scope_by_task`` (a setup), scopable shared
        keys go under ``by_task.<t>``, the v2 meaning; a key ``decided`` (the map's
        settings for the entity) holds is left to the map. Otherwise shared keys
        apply to every task, so two tasks setting one differently is a conflict,
        unless ``decided`` holds that key.
        """
        settings: dict[str, Any] = {}
        shared: dict[str, dict[str, Any]] = {}
        decided_paths = {".".join(p) for p, _ in leaves(decided or {})}
        for task, block in (overrides or {}).items():
            if not self.table.blocks.get(task):
                self.refuse(
                    f"{where}.task_overrides.{task}: the alias table has no task {task!r}"
                )
                continue
            if self.table.procedure(task):
                self.refuse(
                    f"{where}.task_overrides.{task}: {task} becomes procedure "
                    f"{self.table.procedure(task)!r}, which takes no setup or subject settings"
                )
                continue
            conv = convert_block(self.table, task, block)
            for key in conv.unaliased:
                self.refuse(f"{where}.task_overrides.{task}.{key}: no alias")
            for key, (alias, value) in conv.derived.items():
                self.note(
                    f"{where}.task_overrides.{task}.{key} = {value!r} not written: "
                    f"bound from {', '.join(alias.raw.get('from') or [])}"
                )
            for key in conv.dropped:
                self.note(f"{where}.task_overrides.{task}.{key} dropped")
            if conv.task_meta:
                self.refuse(
                    f"{where}.task_overrides.{task}: task metadata {sorted(conv.task_meta)} is not a setting"
                )
            task_part = (conv.settings.get("tasks") or {}).get(task)
            if task_part:
                settings = deep_merge(settings, {"tasks": {task: task_part}})
            for leaf, value in leaves(
                {k: v for k, v in conv.settings.items() if k != "tasks"}
            ):
                path = ".".join(leaf)
                if scope_by_task and leaf[0] in SCOPABLE:
                    if any(
                        path == d or path.startswith(d + ".") for d in decided_paths
                    ):
                        self.note(
                            f"{where}.task_overrides.{task}: {path} = {value!r} not "
                            "written for the task: the map sets it for the setup"
                        )
                    else:
                        set_path(settings, ["by_task", task, *leaf], value)
                    continue
                shared.setdefault(path, {})[task] = value
        for path, by_task in sorted(shared.items()):
            values = list(by_task.values())
            if any(v != values[0] for v in values[1:]):
                if any(path == d or path.startswith(d + ".") for d in decided_paths):
                    self.note(
                        f"{where}: shared {path} differs per task in v2 "
                        f"({_brief(by_task)}); the map decides"
                    )
                    continue
                self.refuse(
                    f"{where}: shared {path} differs per task ({_brief(by_task)}); "
                    "schema 3 has one value per setup or subject: decide it in the map"
                )
                continue
            set_path(settings, split_path(path), values[0])
        return settings

    # ---------------------------------------------------------------- setups

    def build_setups(self) -> None:
        v2 = self.v2_files("setups")
        mapped = self.map.get("setups") or {}
        for name in sorted(set(v2) - set(mapped) - self.excluded_setups):
            self.refuse(f"setups/{name}.yaml: the map places no setup {name!r}")
        for name, spec in mapped.items():
            if name in self.excluded_setups:
                continue
            if name not in v2:
                self.refuse(f"map setups.{name}: no setups/{name}.yaml in the v2 tree")
                continue
            self.build_setup(name, spec or {}, read_yaml(v2[name]) or {})

    def build_setup(self, name: str, spec: Mapping, v2: Mapping) -> None:
        where = f"setups/{name}.yaml"
        self.check_file_keys("setup", where, v2)
        machine_name = spec.get("machine")
        machine = self.machines.get(machine_name or "")
        if machine is None or not machine_name:
            self.refuse(
                f"map setups.{name}: machine {machine_name!r} is not in the map"
            )
            return
        uses: dict[str, str] = {}
        for role, entity in (spec.get("uses") or {}).items():
            if isinstance(entity, list):
                entity = self._combined_cameras(machine_name, machine, entity)
            uses[role] = entity
        self._check_setup_devices(where, v2, uses, machine)
        self._check_setup_calibrations(where, v2, uses, machine_name)
        decided = spec.get("settings") or {}
        settings = self.convert_entity_overrides(
            where, v2.get("task_overrides"), decided, scope_by_task=True
        )
        if v2.get("camera_failure"):
            set_path(settings, ["cameras", "failure"], v2["camera_failure"])
        hooks = {k: v for k, v in (v2.get("hooks") or {}).items() if v}
        if hooks and "hooks" not in decided:
            self.refuse(
                f"{where}: hooks {hooks} need a plugin name in the map's setup settings"
            )
        if v2.get("open_ephys_url") and "openephys" not in (
            machine.get("services") or {}
        ):
            self.refuse(
                f"{where}: open_ephys_url set, but machine {machine_name!r} has no openephys service"
            )
        settings = deep_merge(settings, decided)
        box_spec = (
            (self.map["machines"].get(machine_name) or {}).get("boxes") or {}
        ).get(uses.get("box") or "") or {}
        for proc, facts in (box_spec.get("procedures") or {}).items():
            # a box's procedure facts hold for every setup that uses the box
            settings = deep_merge(
                settings, {"procedures": {proc: copy.deepcopy(facts)}}
            )
        out: dict[str, Any] = {
            "id": entity_id("setup", name),
            "machine": machine_name,
            "uses": uses,
        }
        if settings:
            out["settings"] = settings
        self.setups[name] = out

    def _combined_cameras(self, machine_name: str, machine: dict, names: list) -> str:
        """One cameras device holding the groups of several (a setup uses one)."""
        if len(names) == 1:
            return str(names[0])
        combined = "+".join(names)
        devices = machine["devices"]
        if combined not in devices:
            device: dict[str, Any] = {
                "id": entity_id("device", f"{machine_name}/{combined}"),
                "type": CAMERAS,
                "groups": [],
            }
            for n in names:
                part = devices.get(n) or {}
                device["groups"] += copy.deepcopy(part.get("groups") or [])
            devices[combined] = device
            self.note(
                f"machines.{machine_name}.devices.{combined}: groups of {names} as one device (a setup uses one cameras device)"
            )
        return combined

    def _check_setup_devices(
        self, where: str, v2: Mapping, uses: Mapping, machine: dict
    ) -> None:
        roles = {
            "bpod": "bpod",
            "stage": "stage",
            "scale": "scale",
            "pulsepal": "pulsepal",
        }
        lines = key_lines(self.root / where)
        for dev_name, dev in (v2.get("devices") or {}).items():
            role = roles.get(dev_name)
            if role is None or role not in uses:
                self.refuse(
                    f"{where}: device {dev_name!r} has no role in the map's uses"
                )
                continue
            v3 = machine["devices"].get(uses[role]) or {}
            self._check_device_keys(where, dev_name, dev or {}, v3, uses[role], lines)
            for key in ("port", "port_by_path"):
                if (dev or {}).get(key) and (dev or {}).get(key) != v3.get(key):
                    self.refuse(
                        f"{where}: devices.{dev_name}.{key} {dev[key]!r} differs from "
                        f"the map's {uses[role]!r} ({v3.get(key)!r})"
                    )

    def _check_device_keys(
        self,
        where: str,
        dev_name: str,
        dev: Mapping,
        v3: Mapping,
        entity: str,
        lines: Mapping[tuple, int],
    ) -> None:
        """Refuse a v2 device key the map's device neither copies nor states."""
        spec = self._device_spec(where, entity)
        if "copy" in spec:
            return  # the whole v2 block is copied
        for key, value in dev.items():
            if key in DEVICE_KEYS:
                continue
            if key in v3 and _same(v3[key], value):
                continue
            line = lines.get(("devices", dev_name, key))
            self.refuse(
                f"{where}{_at(line)}: devices.{dev_name}.{key} = {value!r} is not "
                f"carried: the map's device {entity!r} "
                + (f"says {v3[key]!r}" if key in v3 else "does not state it")
                + "; add it to the map's device"
            )

    def _device_spec(self, where: str, entity: str) -> Mapping:
        name = Path(where).stem
        machine = ((self.map.get("setups") or {}).get(name) or {}).get("machine")
        devices = ((self.map.get("machines") or {}).get(machine) or {}).get(
            "devices"
        ) or {}
        return devices.get(entity) or {}

    def check_file_keys(self, kind: str, where: str, data: Any) -> None:
        """Refuse each key of a v2 file that migrate does not read (:data:`FILE_KEYS`),
        with its file and line."""
        if not isinstance(data, Mapping):
            return
        lines = key_lines(self.root / where)
        known = [tuple(k.split(".")) for k in FILE_KEYS[kind]]
        for path in _unknown_keys(data, (), known):
            self.refuse(
                f"{where}{_at(lines.get(path))}: {'.'.join(path)} is not a key "
                f"migrate carries ({kind} keys: {', '.join(FILE_KEYS[kind])})"
            )

    def _check_setup_calibrations(
        self, where: str, v2: Mapping, uses: Mapping, machine: str
    ) -> None:
        cal = (v2.get("calibrations") or {}).get("bpod_valve") or {}
        box_name = uses.get("box")
        spec = ((self.map["machines"].get(machine) or {}).get("boxes") or {}).get(
            box_name
        ) or {}
        if "copy_valves" not in spec:
            return
        try:
            source = read_pointer(self.root, spec["copy_valves"]) or {}
        except MigrationError:
            return
        if _points(cal) != _points(source):
            self.refuse(
                f"{where}: valve calibrations differ from box {box_name!r}'s source "
                f"({spec['copy_valves']}); one box has one calibration per valve"
            )
        policy = (
            (self.machines[machine].get("settings") or {}).get("calibration_policy")
        ) or {}
        cals = v2.get("calibrations") or {}
        for key in ("stale_days", "fit_model"):
            if key in cals and key in policy and cals[key] != policy[key]:
                self.refuse(
                    f"{where}: calibrations.{key} {cals[key]!r} differs from the machine's {policy[key]!r}"
                )

    # ---------------------------------------------------------------- tasks

    def build_tasks(self) -> None:
        overlays = self.v2_task_overlays()
        relocations = self.map.get("barcode_relocations") or {}
        role_maps = self.map.get("role_maps") or {}
        for task in sorted(set(overlays) | set(role_maps)):
            if self.table.procedure(task):
                continue
            if task not in self.table.blocks:
                self.refuse(
                    f"tasks/{task}/task.yaml: the alias table has no task {task!r}"
                )
                continue
            overlay = overlays.get(task) or {}
            where = f"tasks/{task}/task.yaml"
            settings = self._convert_level(
                where, task, overlay.get("default"), "default"
            )
            if task in relocations:
                settings = self._relocate(where, task, settings, relocations[task])
            if task in role_maps:
                settings = deep_merge(settings, {"tasks": {task: role_maps[task]}})
            modes = {
                str(m): self._convert_level(where, task, block, f"mode.{m}")
                for m, block in (overlay.get("mode") or {}).items()
            }
            entry: dict[str, Any] = {}
            if settings:
                entry["settings"] = settings
            if modes:
                entry["modes"] = modes
            if entry:
                self.site_tasks[task] = entry

    def _convert_level(self, where: str, task: str, block: Any, label: str) -> dict:
        conv = convert_block(self.table, task, block, label.startswith("mode."))
        for key in conv.unaliased:
            self.refuse(f"{where}: {label}.{key}: no alias")
        for key in conv.dropped:
            self.note(f"{where}: {label}.{key} dropped")
        for key, (alias, value) in conv.derived.items():
            self.note(
                f"{where}: {label}.{key} = {value!r} not written: bound from {', '.join(alias.raw.get('from') or [])}"
            )
        if conv.task_meta:
            self.refuse(
                f"{where}: {label}: task metadata {sorted(conv.task_meta)} belongs to the task package"
            )
        return conv.settings

    def _relocate(self, where: str, task: str, settings: dict, entry: Mapping) -> dict:
        resolution = entry.get("resolution")
        v2 = entry.get("v2") or {}
        conv = convert_block(self.table, task, v2).settings
        found = {p: v for p, v in leaves(conv)}
        present = {p: v for p, v in leaves(settings) if p in found}
        if not present:
            self.note(
                f"{where}: barcode relocation listed, but the file sets no barcode"
            )
            return settings
        if present != found:
            self.refuse(
                f"{where}: barcode values differ from barcode_relocations.{task}.v2; update the map"
            )
            return settings
        if resolution != "package_default":
            self.refuse(
                f"{where}: site barcode {v2} would beat every setup's barcode in schema 3; "
                f"barcode_relocations.{task} has no resolution"
            )
            return settings
        out = copy.deepcopy(settings)
        for path in present:
            node = out
            for part in path[:-1]:
                node = node[part]
            del node[path[-1]]
        self.note(
            f"{where}: site barcode {v2} dropped: the task package default (barcode_relocations)"
        )
        return _prune(out)

    # ---------------------------------------------------------------- procedures

    def build_procedures(self) -> dict[str, dict]:
        overlays = self.v2_task_overlays()
        out: dict[str, dict] = {}
        for name, spec in (self.map.get("procedures") or {}).items():
            spec = dict(spec or {})
            task = spec.get("from_task")
            entry: dict[str, Any] = {}
            for key in ("requires", "settings", "presets"):
                if spec.get(key) is not None:
                    entry[key] = copy.deepcopy(spec[key])
            overlay = overlays.get(task or "") or {}
            if task and overlay:
                where = f"tasks/{task}/task.yaml"
                self._check_procedure(
                    where,
                    task,
                    overlay.get("default"),
                    entry.get("settings") or {},
                    "default",
                )
                presets = entry.get("presets") or {}
                for mode, block in (overlay.get("mode") or {}).items():
                    if mode not in presets:
                        self.refuse(
                            f"{where}: mode {mode!r} has no preset in map procedures.{name}"
                        )
                        continue
                    self._check_procedure(
                        where, task, block, presets[mode], f"mode.{mode}"
                    )
            out[name] = entry
        return out

    def _check_procedure(
        self, where: str, task: str, block: Any, expected: Mapping, label: str
    ) -> None:
        conv = convert_block(self.table, task, block, label.startswith("mode."))
        for key in conv.unaliased:
            self.refuse(f"{where}: {label}.{key}: no alias")
        for key, (_, value) in conv.derived.items():
            self.note(f"{where}: {label}.{key} = {value!r} not written: the box's")
        got = dict(leaves(conv.procedure))
        want = dict(leaves(dict(expected)))
        for path, value in got.items():
            if path in want and not _same(want[path], value):
                self.refuse(
                    f"{where}: {label}.{'.'.join(path)} is {value!r} in schema 3 units, "
                    f"the map says {want[path]!r}; update the map"
                )
            elif path not in want:
                self.refuse(
                    f"{where}: {label}.{'.'.join(path)} is not in the map's procedure"
                )

    # ---------------------------------------------------------------- subjects

    def build_subjects(self) -> dict[str, tuple[dict, dict]]:
        """The subjects by key (subject id); :attr:`Plan.subjects` maps each v2 name
        to its key. A v2 name is split by the subject_dir rule of the namespace the
        migration writes on the machines."""
        split_subject_dir = self.namespace.split_subject_dir
        out: dict[str, tuple[dict, dict]] = {}
        files = self.v2_files("subjects")
        extra: set[str] = set()
        for directory in self.extra_subjects:
            for path in sorted(directory.glob("*.yaml")):
                if path.stem in files:
                    self.refuse(f"{path}: subject {path.stem!r} is also in the tree")
                    continue
                files[path.stem] = path
                extra.add(path.stem)
        named: dict[str, str] = {}
        for name, path in files.items():
            if name in self.excluded_subjects:
                continue
            where = str(path) if name in extra else f"subjects/{name}.yaml"
            try:
                key, fields = (
                    (name, {}) if name.startswith("_") else split_subject_dir(name)
                )
            except ValueError as exc:
                if name in extra:
                    self.note(f"{path}: skipped: {exc}")
                else:
                    self.refuse(f"{where}: {exc}")
                continue
            if key in named:
                self.refuse(f"{where}: subject id {key!r} is also {named[key]}'s")
                continue
            named[key] = where
            v2 = read_yaml(path) or {}
            self.check_file_keys("subject", where, v2)
            if v2.get("name", name) != name:
                self.refuse(
                    f"{where}: name {v2.get('name')!r} differs from the file name"
                )
            identity: dict[str, Any] = dict(fields)
            for item in ("registered", "project", "experiment", "comment", "aliases"):
                if item in v2:
                    identity[item] = v2[item]
            if identity.get("registered") == "":
                identity["registered"] = None
            subject: dict[str, Any] = {
                "id": entity_id("subject", name),
                "identity": identity,
            }
            settings = self.convert_entity_overrides(where, v2.get("task_overrides"))
            if settings:
                subject["settings"] = settings
            state = {t: s for t, s in (v2.get("task_state") or {}).items() if s}
            out[key] = (subject, {"tasks": copy.deepcopy(state)} if state else {})
            self.plan.subjects[name] = key
        return out

    # ---------------------------------------------------------------- checks

    def drop_merged_cameras(self) -> None:
        """Drop camera devices that only exist as part of a combined device."""
        for m_name, machine in self.machines.items():
            used = {
                e
                for s in self.setups.values()
                if s["machine"] == m_name
                for e in s["uses"].values()
            }
            merged = {
                p for name in machine["devices"] if "+" in name for p in name.split("+")
            }
            for name in sorted(merged - used):
                machine["devices"].pop(name, None)
                self.note(
                    f"machines.{m_name}.devices.{name}: only used inside a combined device; not written alone"
                )

    # ---------------------------------------------------------------- host files

    def build_host_files(self) -> None:
        """Complete each machine's host file: camera agent addresses, and the list
        of what it still needs by hand."""
        ensembles: dict[str, dict[str, Any]] = {}
        for name, machine in self.machines.items():
            host = self.plan.host.setdefault(name, {"machine": name})
            agents: dict[str, Any] = {}
            for ref in _camera_files(machine):
                if ref not in ensembles:
                    ensembles[ref] = self._strip_ensemble(ref)
                for agent, url in ensembles[ref].items():
                    if agent in agents and agents[agent]["url"] != url:
                        self.refuse(
                            f"{ref}: camera agent {agent!r} has another address in "
                            f"another file of machine {name!r}"
                        )
                    agents[agent] = {"url": url}
            if agents:
                services = host.setdefault("services", {})
                services["camera_agents"] = dict(sorted(agents.items()))
            todo = []
            if "data" not in (host.get("paths") or {}):
                todo.append("paths.data: the data directory of this host")
            for svc in (self.map["machines"].get(name) or {}).get("services") or {}:
                if "url" not in ((host.get("services") or {}).get(svc) or {}):
                    todo.append(f"services.{svc}.url: the {svc} address")
            if agents:
                todo.append(
                    "services.camera_agents.token: {secret: camera_agent_token}, and "
                    "that secret, if the camera agents take a token (without it: "
                    "$RCE_API_TOKEN)"
                )
            for secret in sorted(_secret_names(host.get("services") or {})):
                todo.append(
                    f"secrets.{secret}: {{file: <path>}} or {{env: <variable>}} "
                    "(where this host keeps it)"
                )
            self.plan.host_todo[name] = todo

    def _strip_ensemble(self, ref: str) -> dict[str, Any]:
        """Rewrite a copied camera ensemble without endpoints; return its agents'
        addresses."""
        if ref not in self.plan.copies:
            return {}
        data = read_yaml(self.plan.copies[ref]) or {}
        agents: dict[str, Any] = {}
        for agent, spec in (
            (data.get("agents") or {}) if isinstance(data, Mapping) else {}
        ).items():
            spec = spec if isinstance(spec, dict) else {}
            url = spec.pop("api_url", None)
            spec.pop("api_token", None)
            if url:
                agents[str(agent)] = _agent_url(str(url))
            else:
                self.refuse(f"{ref}: camera agent {agent!r} has no api_url")
            stream = ((spec.get("camera_config") or {}).get("picamera2") or {}).get(
                "preview_stream"
            ) or {}
            for key, default in (("host", None), ("port", 8001)):
                value = stream.pop(key, None)
                if key == "port" and value not in (None, default):
                    self.note(
                        f"{ref}: agents.{agent} preview stream port {value} dropped; "
                        f"the agent's default is {default}"
                    )
        _drop_key(data, "api_token")
        del self.plan.copies[ref]
        self.plan.rewritten[ref] = yaml.safe_dump(
            data, default_flow_style=False, allow_unicode=True, sort_keys=False
        )
        return agents

    # ---------------------------------------------------------------- plan

    def check_task_files(self) -> None:
        directory = self.root / "tasks"
        for path in sorted(directory.glob("*/task.yaml")) if directory.is_dir() else ():
            rel = path.relative_to(self.root).as_posix()
            self.check_file_keys("task_file", rel, read_yaml(path) or {})

    def build(self) -> Plan:
        self.check_task_files()
        self.build_machines()
        self.build_setups()
        self.build_tasks()
        procedures = self.build_procedures()
        subjects = self.build_subjects()
        self.drop_merged_cameras()
        self.build_host_files()
        files = self.plan.files
        for name, machine in self.machines.items():
            calibrations = split_calibrations(machine)
            files[f"machines/{name}.yaml"] = {
                "machines": {name: _refs_from(machine, "machines")}
            }
            if calibrations:
                files[f"state/machines.{name}.yaml"] = {
                    "machines": {name: {"boxes": calibrations}}
                }
        for name, setup in self.setups.items():
            files[f"setups/{name}.yaml"] = {"setups": {name: setup}}
        for name, entry in self.site_tasks.items():
            files[f"tasks/{name}.yaml"] = {"tasks": {name: entry}}
        for name, (subject, state) in subjects.items():
            files[f"subjects/{name}.yaml"] = {"subjects": {name: subject}}
            if state:
                files[f"state/{name}.yaml"] = {"subjects": {name: {"state": state}}}
        for name, entry in procedures.items():
            files[f"procedures/{name}.yaml"] = {"procedures": {name: entry}}
        for rel, doc in list(files.items()):
            files[rel] = {"schema_version": SCHEMA_VERSION, **doc}
            try:
                layered_parts(rel, files[rel])
            except ValueError as exc:  # ConfigError: a block the shape cannot hold
                self.refuse(str(exc))
        return self.plan


def _scope(settings: Mapping, task: str) -> dict:
    """The settings a run of ``task`` takes from one level, ``by_task`` applied."""
    out = {k: v for k, v in settings.items() if k not in ("tasks", "by_task")}
    block = (settings.get("tasks") or {}).get(task)
    if block:
        out["tasks"] = {task: block}
    scoped = (settings.get("by_task") or {}).get(task)
    if scoped:
        out = deep_merge(out, copy.deepcopy(scoped))
    return out


def _camera_files(machine: Mapping) -> list[str]:
    """The tree-relative config files a machine's camera groups reference."""
    out = []
    for device in (machine.get("devices") or {}).values():
        for group in (device or {}).get("groups") or []:
            ref = ((group or {}).get("settings") or {}).get("config")
            if isinstance(ref, str) and ref not in out:
                out.append(ref)
    return out


def _refs_from(machine: Mapping, folder: str) -> dict:
    """The machine with each camera config reference written relative to
    ``folder``, the tree folder of the file that names it.

    The loader reads a reference relative to the file naming it, so
    ``device_configs/cameras/x.yaml`` named in ``machines/m.yaml`` is written
    ``../device_configs/cameras/x.yaml``. Inside the plan references stay
    tree-relative (host files and the ensemble rewrite read them).
    """
    out = copy.deepcopy(dict(machine))
    for device in (out.get("devices") or {}).values():
        for group in (device or {}).get("groups") or []:
            settings = (group or {}).get("settings") or {}
            ref = settings.get("config")
            if isinstance(ref, str):
                settings["config"] = posixpath.relpath(ref, folder)
    return out


def _secret_names(value: Any) -> set[str]:
    if isinstance(value, Mapping):
        if set(value) == {"secret"}:
            return {str(value["secret"])}
        return {n for v in value.values() for n in _secret_names(v)}
    return set()


def _agent_url(url: str) -> str:
    """A camera agent's address with each run of slashes in its path made one
    (v2 files wrote ``http://<agent>:<port>//api/v1``)."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "", url
    head, slash, path = rest.partition("/")
    path = re.sub(r"/{2,}", "/", slash + path)
    return f"{scheme}{sep}{head}{path}"


def _drop_key(value: Any, key: str) -> None:
    if isinstance(value, dict):
        value.pop(key, None)
        for v in value.values():
            _drop_key(v, key)
    elif isinstance(value, list):
        for v in value:
            _drop_key(v, key)


def split_calibrations(machine: dict) -> dict[str, Any]:
    """Move the valve calibrations out of a machine's boxes, leaving each valve
    declared (``valves: {<n>: {}}``); return them as ``{box: {valves: {n: {calibration}}}}``."""
    out: dict[str, Any] = {}
    for box_name, box in (machine.get("boxes") or {}).items():
        for number, valve in (box.get("valves") or {}).items():
            cal = (valve or {}).pop("calibration", None)
            if cal is not None:
                out.setdefault(box_name, {"valves": {}})["valves"][number] = {
                    "calibration": cal
                }
    return out


def key_lines(path: Path) -> dict[tuple, int]:
    """Return the 1-based line of every mapping key in a YAML file, by key path."""
    out: dict[tuple, int] = {}
    try:
        node = yaml.compose(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return out

    def walk(n: Any, prefix: tuple) -> None:
        if isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                key = (*prefix, str(k.value))
                out.setdefault(key, k.start_mark.line + 1)
                walk(v, key)

    walk(node, ())
    return out


def _at(line: int | None) -> str:
    return f":{line}" if line else ""


def _unknown_keys(data: Mapping, prefix: tuple, known: list[tuple]) -> Iterator[tuple]:
    """Key paths of ``data`` that neither a known key nor a parent of one covers."""
    for key, value in data.items():
        path = (*prefix, str(key))
        if any(path[: len(k)] == k for k in known if len(k) <= len(path)):
            continue
        if isinstance(value, Mapping) and any(
            k[: len(path)] == path for k in known if len(k) > len(path)
        ):
            yield from _unknown_keys(value, path, known)
            continue
        yield path


def _prune(data: Any) -> Any:
    if isinstance(data, dict):
        out = {k: _prune(v) for k, v in data.items()}
        return {k: v for k, v in out.items() if v != {}}
    return data


def _points(cal: Mapping) -> dict:
    return {str(k): (v or {}).get("points") for k, v in (cal or {}).items()}


def _same(a: Any, b: Any) -> bool:
    if (
        isinstance(a, int | float)
        and isinstance(b, int | float)
        and not isinstance(a, bool)
    ):
        return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    return bool(a == b)


def _brief(by_task: Mapping[str, Any]) -> str:
    return ", ".join(f"{t}: {v!r}" for t, v in sorted(by_task.items()))


V2_DIRS = ("setups", "subjects", "tasks", "device_configs")
"""The directories of a v2 tree that migration reads."""


def source_state(root: Path) -> dict[str, Any]:
    """Return the git revision and the dirty state of the v2 files, or ``{}`` outside git.

    Only :data:`V2_DIRS` count: the map and alias table may sit in the same checkout.
    """
    try:
        rev = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--", *V2_DIRS],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return {}
    return {"revision": rev, "dirty": bool(status.strip())}


def plan_migration(
    v2_root: Path,
    map_data: Mapping,
    aliases: Mapping,
    *,
    allow_dirty: bool = False,
    extra_subjects: list[Path] | None = None,
    namespace: str = "msw",
) -> Plan:
    """Build the migration plan for a v2 tree.

    ``extra_subjects`` are directories of v2 subject files outside the tree (retired
    subjects) migrated as well, so a check against an older baseline covers them.
    ``namespace`` is the built-in namespace written on every machine
    (``machines.<m>.namespace``); its subject_dir rule splits the v2 subject names.
    """
    from murineshiftwork.logic.config.io import is_schema3_tree

    v2_root = Path(v2_root)
    if is_schema3_tree(v2_root):
        raise MigrationError(f"{v2_root} is already a schema 3 tree")
    if not (v2_root / "setups").is_dir():
        raise MigrationError(
            f"{v2_root} has no setups/ directory: not a v2 config tree"
        )
    migrator = Migrator(
        v2_root, map_data, AliasTable(aliases), extra_subjects, namespace
    )
    migrator.plan.source = source_state(v2_root)
    if migrator.plan.source.get("dirty") and not allow_dirty:
        migrator.refuse(f"{v2_root} has uncommitted changes; migrate a clean checkout")
    return migrator.build()


class _Dumper(yaml.SafeDumper):
    """Quotes a string of digits (a tag such as ``008``): YAML 1.1 and 1.2 read it
    differently plain, and the strict loader refuses it."""


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    style = "'" if value.isdigit() else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def dump(doc: Mapping[str, Any], header: str = "") -> str:
    """Return a fragment as YAML text the strict loader reads back unchanged."""
    body = yaml.dump(
        doc,
        Dumper=_Dumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=100,
    )
    return header + "---\n" + body


def layered_parts(rel: str, doc: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """One planned fragment in the written shape, as ``(relative path, fragment)``.

    An owner's task and procedure settings are written as top-level overlay
    sections of its file (``tasks.<t>.settings``, ``procedures.<p>.settings``), a
    setup's ``by_task.<t>`` as ``tasks.<t>.settings``, and a task's blocks without
    their ``tasks.<t>`` nesting (``msw-io``'s ``layered_convert``). Each planned file
    defines one owner, so the single-owner rule needs no split; should one, the
    parts go beside it as ``<stem>.<part>.yaml``. ``state/`` files are written as
    planned.

    Raises:
        ConfigError: a block the shape cannot hold without guessing.
    """
    from murineshiftwork.config.layered_convert import convert_fragment

    if rel.startswith("state/"):
        return [(rel, dict(doc))]
    stem, _, _ = rel.rpartition(".")
    return [
        (rel if part is None else f"{stem}.{part}.yaml", body)
        for part, body in convert_fragment(doc, rel)
    ]


def render(plan: Plan) -> dict[str, str]:
    """Return relative path to file text for every fragment of a plan, in the
    written shape (:func:`layered_parts`)."""
    rev = plan.source.get("revision") or "an unversioned tree"
    header = (
        f"{GENERATED} from {rev}. Change the v2 files or the\n"
        "# migration map and migrate again; do not edit this file.\n"
    )
    state_header = (
        f"{GENERATED} from {rev}; runs update it\n"
        "# (state written by msw: subject state, valve calibrations).\n"
    )
    out = {
        part_rel: dump(part, state_header if rel.startswith("state/") else header)
        for rel, doc in sorted(plan.files.items())
        for part_rel, part in layered_parts(rel, doc)
    }
    for rel, text in sorted(plan.rewritten.items()):
        out[rel] = (
            f"{GENERATED} from {rev}: the v2 file without its endpoints\n"
            "# (agent addresses are in each host file, services.camera_agents).\n"
            + text
        )
    return out


def render_hosts(plan: Plan) -> dict[str, str]:
    """Return ``<machine>.yaml`` to the text of each machine's host file: what the
    rig copies to ``~/.msw-machine.yaml``, with what it must still add by hand
    listed at the end. Never part of the tree."""
    rev = plan.source.get("revision") or "an unversioned tree"
    out = {}
    for name, host in sorted(plan.host.items()):
        text = dump(
            {"schema_version": SCHEMA_VERSION, **host},
            f"{GENERATED} from {rev}.\n"
            f"# Host file of machine {name}: copy to ~/.msw-machine.yaml on that host.\n",
        )
        todo = plan.host_todo.get(name) or []
        if todo:
            text += f"{HOST_TODO}\n" + "".join(f"# - {line}\n" for line in todo)
        out[f"{name}.yaml"] = text
    return out


def validate_hosts(texts: Mapping[str, str]) -> list[str]:
    """Parse each host file as a run's bind does; return the problems."""
    from murineshiftwork.config import ConfigError, load_yaml
    from murineshiftwork.config.host import parse_host_file

    problems = []
    for rel, text in sorted(texts.items()):
        try:
            parse_host_file(load_yaml(text, rel), rel)
        except ConfigError as exc:
            problems.append(str(exc))
    return problems


HOST_TODO = "# To add on this host by hand:"


def _not_in(existing: Mapping, rendered: Mapping) -> dict:
    """The part of ``existing`` that ``rendered`` does not write: keys it lacks,
    and below a mapping both hold, the same again."""
    out: dict = {}
    for key, value in existing.items():
        if key not in rendered:
            out[key] = copy.deepcopy(value)
        elif isinstance(value, Mapping) and isinstance(rendered[key], Mapping):
            below = _not_in(value, rendered[key])
            if below:
                out[key] = below
    return out


def keep_host_keys(
    texts: Mapping[str, str], out_dir: Path
) -> tuple[dict[str, str], dict[str, list[str]], dict[str, list[str]]]:
    """The host files to write, each keeping the keys its file in ``out_dir``
    holds and migrate does not write (``paths.data``, a camera agent added on the
    rig); per file the dotted keys kept, and the keys migrate writes whose value
    the file had changed (they take migrate's value again).

    A file that does not parse is replaced as before (its keys are not kept).
    """
    out: dict[str, str] = {}
    kept: dict[str, list[str]] = {}
    changed: dict[str, list[str]] = {}
    for rel, text in texts.items():
        path = Path(out_dir) / rel
        out[rel] = text
        if not path.is_file():
            continue
        try:
            existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        rendered = yaml.safe_load(text) or {}
        if not isinstance(existing, Mapping) or not isinstance(rendered, Mapping):
            continue
        owned = [
            ".".join(p)
            for p, value in leaves(rendered)
            if _value_at_path(existing, p) is not _MISSING
            and _value_at_path(existing, p) != value
        ]
        if owned:
            changed[rel] = owned
        extra = _not_in(existing, rendered)
        if not extra:
            continue
        kept[rel] = [".".join(p) for p, _ in leaves(extra)]
        head, body = text.split("---\n", 1)
        todo = body[body.index(HOST_TODO) :].splitlines() if HOST_TODO in body else []
        # what is left to add by hand, without what the file now holds
        todo = [
            line
            for line in todo
            if not any(line.startswith(f"# - {key}:") for key in kept[rel])
        ]
        tail = "\n".join(todo) + "\n" if len(todo) > 1 else ""
        out[rel] = dump(deep_merge(dict(rendered), extra), head) + tail
    return out, kept, changed


_MISSING = object()


def _value_at_path(data: Any, path: tuple) -> Any:
    for part in path:
        if not isinstance(data, Mapping):
            return _MISSING
        match = [k for k in data if str(k) == part]
        if not match:
            return _MISSING
        data = data[match[0]]
    return data


def file_hashes(
    texts: Mapping[str, str], plan: Plan, extra: Mapping[str, bytes]
) -> dict[str, str]:
    """sha256 of every tree file migrate writes but ``state/`` (runs write state)
    and ``.msw/migrate.yaml`` (which records these): ``--update`` warns when a file
    no longer has the content it was written with."""
    data: dict[str, bytes] = {rel: t.encode("utf-8") for rel, t in texts.items()}
    data.update(extra)
    data[".gitignore"] = GITIGNORE.encode("utf-8")
    for rel, src in plan.copies.items():
        data[rel] = Path(src).read_bytes()
    return {
        rel: hashlib.sha256(blob).hexdigest()
        for rel, blob in sorted(data.items())
        if not rel.startswith("state/") and rel != f"{RULES_DIR}/migrate.yaml"
    }


def recorded_hashes(tree: Path) -> tuple[dict[str, str], dict[str, str]]:
    """The tree file and host file hashes ``.msw/migrate.yaml`` records (empty for
    a tree migrated before they were recorded)."""
    path = Path(tree) / RULES_DIR / "migrate.yaml"
    try:
        meta = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}, {}
    if not isinstance(meta, Mapping):
        return {}, {}
    return dict(meta.get("files") or {}), dict(meta.get("hosts") or {})


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_hosts(texts: Mapping[str, str], out_dir: Path, tree: Path) -> list[Path]:
    """Write the host files into ``out_dir`` (created; files of the same name are
    replaced), never inside ``tree``."""
    out_dir, tree = Path(out_dir).resolve(), Path(tree).resolve()
    if out_dir == tree or out_dir.is_relative_to(tree):
        raise MigrationError(
            f"{out_dir} is inside the tree {tree}: host files are per host, "
            "never part of the tree"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for rel, text in sorted(texts.items()):
        path = out_dir / rel
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


GENERATED = "# Generated by `msw config migrate`"
"""How every fragment migrate writes starts: ``--update`` replaces only these."""
SECTION_DIRS = ("machines", "setups", "tasks", "procedures", "subjects")
RULES_DIR = ".msw"
"""The tree's copy of the rules it was migrated with: ``aliases.yaml`` (the v2 key
table a run reads v2 names through), ``map.yaml``, and ``migrate.yaml`` (their
hashes and the v2 revision). The loader does not read it."""


def rules_files(
    plan: Plan,
    map_text: bytes,
    aliases_text: bytes,
    files: Mapping[str, str] | None = None,
    hosts: Mapping[str, str] | None = None,
) -> dict[str, bytes]:
    """The tree's ``.msw/`` files: the rules as given, byte for byte, and their
    hashes; with ``files`` and ``hosts`` also the sha256 of every tree file
    (:func:`file_hashes`) and host file migrate writes, for ``--update`` to warn
    on hand edits."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        core = version("msw-core")
    except PackageNotFoundError:  # pragma: no cover - source checkout
        core = None
    meta = {
        "schema_version": WRITTEN_SCHEMA,
        "v2_revision": plan.source.get("revision"),
        "map_sha256": hashlib.sha256(map_text).hexdigest(),
        "aliases_sha256": hashlib.sha256(aliases_text).hexdigest(),
        "msw_core": core,
    }
    if files is not None:
        meta["files"] = dict(sorted(files.items()))
    if hosts is not None:
        meta["hosts"] = dict(sorted(hosts.items()))
    head = (
        f"{GENERATED}: the rules this tree was migrated with.\n"
        "# A run reads v2 key names through aliases.yaml.\n"
    )
    return {
        f"{RULES_DIR}/map.yaml": map_text,
        f"{RULES_DIR}/aliases.yaml": aliases_text,
        f"{RULES_DIR}/migrate.yaml": dump(meta, head).encode("utf-8"),
    }


def validate(texts: Mapping[str, str]) -> list[str]:
    """Load rendered fragments the way the schema 3 loader does; return the problems.

    Section and state files are parsed by the strict YAML loader and merged into
    one master document as a run loads it (``merge_layered``: names unique, the
    single-owner rule, overlays); other files (rewritten references) are parsed
    strictly.
    """
    from murineshiftwork.config import ConfigError, load_yaml
    from murineshiftwork.config.layered import merge_layered

    problems: list[str] = []
    fragments = []
    for rel, text in sorted(texts.items(), key=lambda kv: _load_order(kv[0])):
        try:
            data = load_yaml(text, rel)
        except ConfigError as exc:
            problems.append(str(exc))
            continue
        if rel.split("/", 1)[0] in (*SECTION_DIRS, "state"):
            fragments.append((rel, data))
    if not problems:
        try:
            merge_layered(fragments)
        except ConfigError as exc:
            problems.append(str(exc))
    return problems


def _load_order(rel: str) -> tuple[int, str]:
    head, _, rest = rel.partition("/")
    rank = SECTION_DIRS.index(head) if head in SECTION_DIRS else len(SECTION_DIRS)
    return rank, rest


#: The tree's ``.gitignore``: the runtime files a run writes into the tree
GITIGNORE = (
    "# Written by `msw config migrate`. Runtime files of runs on this tree:\n"
    "# the OS lock of the state files, never committed.\n"
    "state/.lock\n"
)


def write(
    plan: Plan,
    texts: Mapping[str, str],
    out_dir: Path,
    extra: Mapping[str, bytes] | None = None,
) -> list[Path]:
    """Write the rendered fragments and the copied files into an empty directory.

    The tree also gets a ``.gitignore`` for the runtime files a run writes into it
    (``state/.lock``), so a checkout of the tree does not count them as changes. It
    is written here, not rendered: it is no fragment for the loader to read.
    ``extra`` are further files by relative path (the ``.msw/`` rules).
    """
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise MigrationError(f"{out_dir} is not empty; migrate into a new directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    gitignore = out_dir / ".gitignore"
    gitignore.write_text(GITIGNORE, encoding="utf-8")
    written = [gitignore]
    for rel, data in sorted((extra or {}).items()):
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        written.append(path)
    for rel, text in sorted(texts.items()):
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    for rel, src in sorted(plan.copies.items()):
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Path(src).read_bytes())
        written.append(path)
    return written
