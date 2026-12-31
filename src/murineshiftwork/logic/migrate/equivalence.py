"""Equivalence report: a v2 resolved-settings baseline against a migrated schema 3 tree.

The baseline holds one JSON record per task x mode x setup x subject
(``<task>/<mode or _no_mode>/<setup>/<subject>.json``) with the flat settings the v2
chain resolved, their provenance (one key per leaf), the run-level values the setup
resolved (``run``) and valve open times sampled per calibrated valve.

For each record, read one at a time:

1. Skip it when its setup or subject is excluded by the map, or the subject is not in
   the migrated tree (retired subjects), and count why. A baseline names a subject by
   its v2 name, the folder name; it joins the tree's subject whose built folder name
   it is.
2. Resolve the same combination of the migrated tree with the layered resolve
   (``resolve_layered``). The task package's level 0 (:func:`load_package`) is passed
   as the package defaults; its modes are the package modes, below the config's mode
   block, and its ``requires`` the package ``requires``, below the task's. A task
   that becomes a procedure resolves as a procedure run: the package level 0 is the
   procedure's defaults and the package modes its presets, under the procedure
   file's presets.
3. Rebuild the v2 value of every key of the record from the run (:mod:`.view`), and
   look for schema 3 values that no key of the record accounts for. Then build the
   settings a run hands the task as ``msw run`` builds them (:func:`present_rule`
   through :func:`~.view.v2_task_settings`, plus the keys the run injects,
   :data:`~.view.RUNTIME_KEYS`): a key of the record a run would not hand the task
   is ``missing``, although its value can be rebuilt.
4. A difference is *expected* when an entry of the map's ``expected_differences``
   matches its setup, task and key (or, for a refusal, the error); any other is
   *unexpected*.

An entry of ``expected_differences`` names what it explains:

- ``keys`` (the v2 keys) or ``refusal`` (the error class) with an optional
  ``message`` (a substring of the error);
- ``kinds``, ``setups``, ``tasks`` and ``modes`` limit it to those kinds of difference,
  setups, tasks and modes (a procedure's presets; ``_no_mode`` for a record without
  one) (absent or ``all``: any; ``{except: [...]}``: all but those);
- ``rewrite`` pins the values: the rules turn the v2 value into schema 3 terms, and
  the entry explains a ``changed`` key only when the rewritten v2 value then equals
  the schema 3 value. Without ``rewrite`` an entry accepts any value of its keys, so
  an entry whose keys carry more than the intended change (a camera group holds
  every unit's hardware id) should rewrite.
- ``values`` pins whole values: a list of ``{v2: A, v3: B}`` pairs, and the entry
  explains a difference only when its v2 and schema 3 values equal one pair
  (``v2: null`` for an ``added`` key). For a short value (a valve list, a barcode
  duration) the pair is the whole decision.

A rewrite rule applies to every string in the v2 value (in mappings and lists):

- ``{from: A, to: B}`` replaces a string equal to ``A``;
- ``{prefix: A, to: B}`` replaces a leading ``A`` (paths moved below another root);
- ``field: F`` limits the rule to strings held under a mapping key ``F``.

A normaliser was chosen over ``v2``/``v3`` value patterns: the entry states the one
change it explains, and every other part of the value is still compared, without
copying it into the map. (The entries' ``v2``/``v3`` keys stay free text for the
reader.)

A record is ``equal`` with no differences, ``expected`` when all its differences are
expected, else ``unexpected``. Dropped keys are not compared: dropping them is the
alias table's decision.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from murineshiftwork.logic.migrate.aliases import Alias, AliasTable
from murineshiftwork.logic.migrate.tree import convert_block, deep_merge, leaves
from murineshiftwork.logic.migrate.view import (
    ABSENT,
    CONFIG_DIR,
    RUNTIME_KEYS,
    RunView,
    get,
    v2_task_settings,
    v2_value,
)

NO_MODE = "_no_mode"
REL_TOL = 1e-9
SAMPLES_PER_GROUP = 3


@dataclass
class Diff:
    key: str
    kind: str  # changed | missing | added | refused
    v2: Any = None
    v3: Any = None


@dataclass
class Report:
    """Counts and grouped differences; small enough to keep for every record."""

    records: int = 0
    equal: int = 0
    expected: int = 0
    unexpected: int = 0
    skipped: Counter = field(default_factory=Counter)
    skipped_subjects: set = field(default_factory=set)
    expected_by_id: Counter = field(default_factory=Counter)
    groups: dict[tuple, dict] = field(default_factory=dict)
    unreached: dict[str, set] = field(default_factory=lambda: defaultdict(set))
    per_task: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    @property
    def ok(self) -> bool:
        return self.unexpected == 0


VALVE_TOL_S = 1e-5
"""Valve open times are a numerical fit, inverted on a grid: its last digits follow the
fitting library's version. 10 us is a tenth of the state machine's timer resolution, so
anything within it opens the valve for the same time."""


def same(a: Any, b: Any) -> bool:
    """Equal as JSON values, floats within a relative tolerance; ints equal floats."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b if isinstance(a, bool) and isinstance(b, bool) else False
    if isinstance(a, int | float) and isinstance(b, int | float):
        return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=1e-12)
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        ka, kb = {str(k) for k in a}, {str(k) for k in b}
        if ka != kb:
            return False
        sa, sb = {str(k): v for k, v in a.items()}, {str(k): v for k, v in b.items()}
        return all(same(sa[k], sb[k]) for k in ka)
    if isinstance(a, list | tuple) and isinstance(b, list | tuple):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def iter_records(baseline: Path) -> Iterator[tuple[Path, dict]]:
    """Yield (path, record) for every baseline record, sorted, one at a time."""
    for tdir in sorted(p for p in Path(baseline).iterdir() if p.is_dir()):
        for mdir in sorted(tdir.iterdir()):
            for sdir in sorted(mdir.iterdir()):
                for path in sorted(sdir.glob("*.json")):
                    with path.open(encoding="utf-8") as f:
                        yield path, json.load(f)


LEVEL0_FILE = "task.v3.yaml"
"""A task package's level 0 in the schema 3 shape, next to its code."""
V2_PACKAGE_FILE = "task.yaml"
"""The v2 form of a package's defaults; read only for a package without
:data:`LEVEL0_FILE`."""


def find_task_dirs(extra: list[Path] | None = None) -> dict[str, Path]:
    """Return task name to the directory holding its package level 0.

    Looks in the given directories (each holding ``<task>/task.v3.yaml`` or
    ``<task>/task.yaml``) and in every installed ``murineshiftwork.tasks`` location,
    without importing task code. The first directory that has the task wins.
    """
    import importlib.util

    roots = list(extra or [])
    spec = importlib.util.find_spec("murineshiftwork.tasks")
    if spec and spec.submodule_search_locations:
        roots += [Path(p) for p in spec.submodule_search_locations]
    out: dict[str, Path] = {}
    for root in roots:
        found = {
            path.parent
            for name in (LEVEL0_FILE, V2_PACKAGE_FILE)
            for path in Path(root).glob(f"*/{name}")
        }
        for directory in sorted(found):
            out.setdefault(directory.name, directory)
    return out


@dataclass
class Package:
    """A task package's level 0 in schema 3 form."""

    settings: dict[str, Any]
    modes: dict[str, dict[str, Any]]
    requires: list[str]
    version: int | None
    session_type: str | None
    problems: list[str]
    found: bool = True
    """Whether a package level 0 was found (else it is empty)."""
    v2_keys: dict[str, frozenset[str]] = field(default_factory=dict)
    """Dotted v2 keys the package declares, the ones its task code is handed:
    ``""`` for the defaults, each mode by name (every parent of a key is listed
    too). From ``task.v3.yaml`` through the alias table (:func:`declared_keys`), or
    the keys of the v2 ``task.yaml``."""
    source: str | None = None
    """The file level 0 was read from (``task.v3.yaml`` or ``task.yaml``)."""

    def declares(self, key: str, mode: str | None) -> bool:
        """Whether the package's defaults, or the mode's block, hold ``key``."""
        keys = self.v2_keys.get("", frozenset()) | self.v2_keys.get(
            mode or "", frozenset()
        )
        return key in keys


def load_package(
    task: str, task_dir: Path | None, table: AliasTable, relocated: Mapping | None
) -> Package:
    """A task package's level 0: its ``task.v3.yaml`` as it is, or, for a package
    without one, its v2 ``task.yaml`` converted through the alias table (with the
    map's barcode relocation)."""
    if task_dir is not None and (task_dir / LEVEL0_FILE).is_file():
        return load_level0(task, task_dir / LEVEL0_FILE, table)
    from murineshiftwork.logic.migrate.tree import read_yaml

    found = task_dir is not None and (task_dir / V2_PACKAGE_FILE).is_file()
    raw = read_yaml(task_dir / V2_PACKAGE_FILE) if found and task_dir else {}
    raw = raw or {}
    problems: list[str] = []
    proc = table.procedure(task)

    def level(block: Any, label: str) -> dict:
        conv = convert_block(table, task, block, label.startswith("mode."))
        for key in conv.unaliased:
            problems.append(f"package {task}: {label}.{key}: no alias")
        if not proc:
            return conv.settings
        # a procedure run takes the procedure's own flat keys only
        for path, _ in leaves(conv.settings):
            problems.append(
                f"package {task}: {label}.{'.'.join(path)}: not a {proc} setting"
            )
        return conv.procedure

    settings = level(raw.get("default"), "default")
    meta = convert_block(table, task, raw.get("default")).task_meta
    if relocated:
        settings = deep_merge(settings, convert_block(table, task, relocated).settings)
    modes = {str(m): level(b, f"mode.{m}") for m, b in (raw.get("mode") or {}).items()}
    version = raw.get("version")
    return Package(
        settings=settings,
        modes=modes,
        requires=list(meta.get("requires") or []),
        version=int(version) if version is not None else None,
        session_type=raw.get("session_type"),
        problems=problems,
        found=found,
        v2_keys={
            "": _dotted_keys(raw.get("default")),
            **{str(m): _dotted_keys(b) for m, b in (raw.get("mode") or {}).items()},
        },
        source=V2_PACKAGE_FILE if found else None,
    )


def load_level0(task: str, path: Path, table: AliasTable) -> Package:
    """Read a package's ``task.v3.yaml``: ``tasks.<task>`` (``version``,
    ``requires``, ``settings``, ``modes``), or for a task that becomes a procedure
    ``procedures.<p>`` (``settings``, ``presets``). The values are taken as they
    are; the alias table only says which v2 keys the task code is handed."""
    from murineshiftwork.logic.migrate.tree import read_yaml

    raw = read_yaml(path) or {}
    proc = table.procedure(task)
    section, name, modes_key = (
        ("procedures", proc, "presets") if proc else ("tasks", task, "modes")
    )
    where = f"package {task}: {path.name}"
    problems: list[str] = []
    if raw.get("schema_version") != 3:
        problems.append(f"{where}: schema_version {raw.get('schema_version')!r}, not 3")
    block = (raw.get(section) or {}).get(name)
    if not isinstance(block, Mapping):
        problems.append(f"{where}: no {section}.{name}")
        block = {}
    settings = dict(block.get("settings") or {})
    modes = {str(m): dict(b or {}) for m, b in (block.get(modes_key) or {}).items()}
    requires = list(block.get("requires") or [])
    version = block.get("version")
    return Package(
        settings=settings,
        modes=modes,
        requires=requires,
        version=int(version) if version is not None else None,
        session_type=None,
        problems=problems,
        v2_keys=declared_keys(table, task, settings, modes, requires),
        source=LEVEL0_FILE,
    )


def declared_keys(
    table: AliasTable,
    task: str,
    settings: Mapping[str, Any],
    modes: Mapping[str, Mapping[str, Any]],
    requires: Sequence[str],
) -> dict[str, frozenset[str]]:
    """The v2 keys a schema 3 level 0 declares, per level (``""``: the defaults).

    A key is declared when the level holds the path the alias table moves it to
    (a common entry gives way to the task's own entry for the same path), when it
    becomes the task's ``requires`` and the package requires roles, or when it is
    bound at bind and the task's own block names it: the table names a bound key
    for a task because its code reads it. The common bound entries (ports, the
    config dir, the reward substance) reach a task only through its own entry.
    """
    from murineshiftwork.logic.migrate.tree import split_path

    proc = table.procedure(task)
    entries = table.entries(task)
    own_to = {a.to for k, a in entries.items() if a.to and table.own(task, k)}

    def holds(level: Mapping[str, Any], path: list[str]) -> bool:
        node: Any = level
        for part in path:
            if not isinstance(node, Mapping) or part not in node:
                return False
            node = node[part]
        return True

    def keys(level: Mapping[str, Any], defaults: bool) -> frozenset[str]:
        out: set[str] = set()
        for key, alias in entries.items():
            own = table.own(task, key)
            to = alias.to or ""
            if alias.status == "dropped" or key.startswith("run."):
                continue
            if alias.status == "derived-at-bind":
                hit = defaults and own
            elif to == "task.requires":
                hit = defaults and bool(requires)
            elif not own and to in own_to:
                hit = False
            elif to.startswith("settings."):
                hit = holds(level, split_path(to)[1:])
            elif proc and to.startswith(f"procedures.{proc}.settings."):
                hit = holds(level, split_path(to)[3:])
            else:
                hit = False
            if hit:
                parts = key.split(".")
                out |= {".".join(parts[:n]) for n in range(1, len(parts) + 1)}
        return frozenset(out)

    return {
        "": keys(settings, True),
        **{str(m): keys(block, False) for m, block in modes.items()},
    }


def _dotted_keys(block: Any, prefix: str = "") -> frozenset[str]:
    out: set[str] = set()
    for key, value in (block or {}).items() if isinstance(block, Mapping) else ():
        dotted = f"{prefix}{key}"
        out.add(dotted)
        if isinstance(value, Mapping) and value:
            out |= _dotted_keys(value, dotted + ".")
    return frozenset(out)


def alias_reach(table: AliasTable, task: str) -> tuple[str, ...]:
    """The settings paths (below ``settings.``) the alias table reads for ``task``:
    every entry's ``to`` and ``from``; a procedure's ``procedures.<p>.settings.<k>``
    is ``procedures.<p>.<k>`` there, as in a run's settings."""
    out = set()
    for alias in table.entries(task).values():
        for path in [alias.to, *(alias.raw.get("from") or [])]:
            if path and path.startswith("settings."):
                out.add(path.removeprefix("settings."))
            if path and path.startswith("procedures."):
                parts = path.split(".")
                out.add(".".join(["procedures", parts[1], *parts[3:]]))
    return tuple(sorted(out))


def reached(table: AliasTable, task: str, dotted: str, reach: Sequence[str]) -> bool:
    """Whether a settings leaf (dotted, below ``settings.``) reaches the v2 task:
    the table maps it (``to``), derives from it (``from``), or names it under the
    task's block (a key dropped on purpose included)."""
    if any(dotted == r or dotted.startswith(r + ".") for r in reach):
        return True
    procedure = table.procedure(task)
    for prefix in (f"tasks.{task}.", f"procedures.{procedure}." if procedure else ""):
        rest = dotted.removeprefix(prefix) if prefix else dotted
        if rest != dotted and table.lookup_prefix(task, rest) is not None:
            return True
    return False


class Equivalence:
    """Resolves records of a baseline against a migrated tree and compares them.

    The tree is loaded as one master document (``load_layered``): the tree's files
    and the run's own ``-f`` files, or the ``-f`` files alone when there is no tree
    (``v3_root`` ``None``). Each run is resolved by its level order
    (``resolve_layered``) with the task package's level 0, modes, presets,
    ``requires`` and version as resolve inputs.
    """

    def __init__(
        self,
        v3_root: Path | None,
        map_data: Mapping,
        aliases: Mapping,
        task_dirs: Mapping[str, Path],
        extra_files: Sequence[Path] = (),
        *,
        source: Any = None,
        reference_root: Path | None = None,
        host_dir: Path | None = None,
        loaded: Any = None,
        load_reference: Any = None,
    ):
        """``source`` (a ``RunSource``) is recorded in every run. ``reference_root``
        is where files referenced by devices are read from without a tree.
        ``host_dir`` holds the host files (``<machine>.yaml``, as migrate writes
        them) whose ``paths`` the bind rules read. ``loaded`` is a master document
        already loaded (a source bundle's), with ``load_reference`` reading the
        files its devices reference; the tree and ``extra_files`` are not read
        then."""
        from murineshiftwork.config import Translation, load_yaml
        from murineshiftwork.config.layered import load_layered
        from murineshiftwork.config.resolve import file_reference_loader

        self.root = Path(v3_root) if v3_root is not None else None
        self.map = map_data
        self.table = AliasTable(aliases)
        # the alias table and map a run is translated through: part of its hash
        self.translation = Translation.of(aliases, map_data)
        self.loaded = (
            loaded
            if loaded is not None
            else load_layered(
                self.root,
                list(extra_files),
                source=source,
                reference_root=reference_root,
            )
        )
        excluded = map_data.get("excluded") or {}
        self.excluded_setups = set(excluded.get("setups") or [])
        self.excluded_subjects = set(excluded.get("subjects") or [])
        self.expected = list(map_data.get("expected_differences") or [])
        for entry in self.expected:
            check_rewrite(entry)
        self.host_paths: dict[str, dict[str, str]] = {}
        for path in sorted(Path(host_dir).glob("*.yaml")) if host_dir else ():
            doc = load_yaml(path.read_text(encoding="utf-8"), path.name)
            self.host_paths[doc["machine"]] = dict(doc.get("paths") or {})
        relocations = {
            t: e.get("v2")
            for t, e in (map_data.get("barcode_relocations") or {}).items()
            if e.get("resolution") == "package_default"
        }
        self.packages: dict[str, Package] = {}
        for task in self.table.tasks():
            self.packages[task] = load_package(
                task, task_dirs.get(task), self.table, relocations.get(task)
            )
        self.problems = [p for pkg in self.packages.values() for p in pkg.problems]
        self.document = self.loaded.document
        self.config = self.loaded
        self.session_tasks = [
            t for t in self.table.tasks() if not self.table.procedure(t)
        ]
        self.procedures = sorted(
            {p for t in self.table.tasks() if (p := self.table.procedure(t))}
        )
        self._reach_cache: dict[str, tuple[str, ...]] = {}
        self._subject_names: dict[str, dict[str, tuple[str, str]]] = {}
        self.namespaces: dict[str, Any] | None = None  # built-in content carried
        self._unreached_paths: dict[str, set] = defaultdict(set)
        self.load_reference = (
            load_reference
            if load_reference is not None
            else cache(file_reference_loader(self.root))
            if self.root is not None
            else None
        )
        from murineshiftwork.config.claims import claim_set

        self.claims = claim_set()  # discovered once, not per resolve

    # ---------------------------------------------------------------- one record

    def skip_reason(self, combo: Mapping) -> str | None:
        """Why a baseline combination is not resolved against this tree, if it is not."""
        if combo["setup"] in self.excluded_setups:
            return "excluded setup"
        if combo["subject"] in self.excluded_subjects:
            return "excluded subject"
        if combo["setup"] not in self.document.setups:
            return "setup not in the schema 3 tree"
        if self.subject_key(combo["subject"], combo["setup"]) is None:
            return "subject not in the schema 3 tree"
        if combo["task"] not in self.packages:
            return "task not in the alias table"
        return None

    def subject_key(self, name: str, setup: str) -> str | None:
        """The key of the subject ``name`` selects in a run of ``setup`` (its key,
        its folder name under the setup's namespace, so a v2 baseline's subject,
        or an alias), or None."""
        from murineshiftwork.config import subject_names
        from murineshiftwork.config.layered_resolve import run_namespace

        subjects = self.document.subjects
        if name in subjects:
            return name
        for key, subject in subjects.items():
            if name in subject.identity.aliases:
                return key
        if name.startswith("_"):
            return None  # a test subject's folder name is its key
        cache = getattr(self, "_subject_names", None)
        if not isinstance(cache, dict):
            cache = self._subject_names = {}
        if setup not in cache:
            namespace = run_namespace(
                self.loaded,
                setup,
                load_reference=self.load_reference,
                builtins=getattr(self, "namespaces", None),
            ).namespace
            cache[setup] = subject_names(self.document.subjects, namespace)
        found = cache[setup].get(name)
        return found[0] if found else None

    def request(
        self,
        combo: Mapping,
        run_id: str | None = None,
        overrides: Mapping[str, Any] | None = None,
        files: Sequence[Any] = (),
    ) -> Any:
        """The schema 3 request for a baseline combination.

        v2 ran procedures as tasks with a subject; schema 3 runs them without one.
        ``overrides`` are run-level settings; ``files`` the extra files' ``FileRef``
        (record only).
        """
        from murineshiftwork.config import RunRequest

        task, mode = combo["task"], combo["mode"] or None
        kw: dict[str, Any] = {"run_id": run_id} if run_id else {}
        if overrides:
            kw["overrides"] = overrides
        if files:
            kw["files"] = tuple(files)
        proc = self.table.procedure(task)
        if proc:
            return RunRequest.procedure_run(combo["setup"], proc, preset=mode, **kw)
        subject = self.subject_key(combo["subject"], combo["setup"]) or combo["subject"]
        return RunRequest.session(combo["setup"], subject, task, mode=mode, **kw)

    def resolve_combo(
        self, combo: Mapping, run_id: str | None = None, request: Any = None
    ) -> Any:
        """Resolve a baseline combination with its task package's level 0.

        ``request`` replaces the one :meth:`request` would build.

        Raises:
            ConfigError: the tree refuses the run.
        """
        return self.resolution(combo, run_id, request).run

    def resolution(
        self,
        combo: Mapping,
        run_id: str | None = None,
        request: Any = None,
        *,
        machine: str | None = None,
    ) -> Any:
        """The run of :meth:`resolve_combo` with its provenance and essential
        overrides (a ``Resolution``). ``machine`` is the host's machine, which must
        be the setup's.

        Raises:
            ConfigError: the tree refuses the run.
        """
        from murineshiftwork.config.layered_resolve import resolve_layered

        pkg = self.packages[combo["task"]]
        request = request or self.request(combo, run_id)
        kw: dict[str, Any] = {
            "package_defaults": pkg.settings,
            "package_requires": pkg.requires,
            "known_tasks": self.session_tasks,
            "known_procedures": self.procedures,
            "machine": machine,
            "claims": self.claims,
            "translation": self.translation,
        }
        if self.load_reference is not None:
            kw["load_reference"] = self.load_reference
        if getattr(self, "namespaces", None):
            kw["namespaces"] = self.namespaces
        if request.kind == "procedure":
            return resolve_layered(
                self.loaded, request, package_presets=pkg.modes, **kw
            )
        return resolve_layered(
            self.loaded,
            request,
            package_modes=pkg.modes,
            task_version=pkg.version,
            **kw,
        )

    def compare(self, record: Mapping) -> tuple[str, list[Diff]]:
        """Return ('skip:<why>' | 'ok', diffs) for one baseline record."""
        from murineshiftwork.config import ConfigError
        from murineshiftwork.config.frozen import thaw

        combo = record["combination"]
        task = combo["task"]
        why = self.skip_reason(combo)
        if why:
            return f"skip:{why}", []
        try:
            run = self.resolve_combo(combo)
        except ConfigError as exc:
            return "ok", [Diff(key=type(exc).__name__, kind="refused", v3=str(exc))]
        # what bind refuses from the run alone (a valve the box does not declare)
        from murineshiftwork.logic.bind import undeclared_valves

        refused = undeclared_valves(run)
        if refused:
            return "ok", [Diff(key="BindError", kind="refused", v3="; ".join(refused))]
        pkg = self.packages[task]
        machine = self.document.setups[combo["setup"]].machine
        view = RunView(
            task=task,
            settings=thaw(run.settings),
            requires=tuple(run.requires),
            uses=thaw(run.uses),
            devices=thaw(run.devices),
            boxes=thaw(run.boxes),
            host_paths={**self.host_paths.get(machine, {}), "config": CONFIG_DIR},
            package={"session_type": pkg.session_type, "version": pkg.version},
            procedure=self.table.procedure(task),
        )
        diffs = self._diff(task, record, view)
        present = present_rule(self, task, combo.get("mode"), run)
        return "ok", diffs + self._not_handed(task, record, view, present, diffs)

    def _not_handed(
        self,
        task: str,
        record: Mapping,
        view: RunView,
        present: Any,
        found: Sequence[Diff],
    ) -> list[Diff]:
        """The record's keys a run would not hand the task: what ``msw run`` hands
        it is :func:`~.view.v2_task_settings` filtered by the run's
        :func:`present_rule`, and the keys it injects itself (:data:`~.view.
        RUNTIME_KEYS`). Rebuilding a key's value (:meth:`_diff`) does not mean the
        task is given it."""
        handed = _dotted(v2_task_settings(self.table, view, present)) | RUNTIME_KEYS
        reported = {d.key for d in found if d.kind == "missing"}
        settings = record.get("settings") or {}
        out = []
        for key in record.get("provenance") or {}:
            hit = self.table.lookup_prefix(task, key)
            if hit is None or hit[0].status == "dropped" or key in reported:
                continue
            parts = key.split(".")
            if any(".".join(parts[:n]) in handed for n in range(1, len(parts) + 1)):
                continue
            out.append(Diff(key, "missing", _v2(settings, key), None))
        return out

    def _diff(self, task: str, record: Mapping, view: RunView) -> list[Diff]:
        diffs: list[Diff] = []
        settings = record.get("settings") or {}
        keys = list(record.get("provenance") or {})
        covered: set[str] = set()
        for key in keys:
            hit = self.table.lookup_prefix(task, key)
            if hit is None:
                diffs.append(Diff(key, "changed", _v2(settings, key), "<no alias>"))
                continue
            alias, rest = hit
            if alias.to:
                covered.add(alias.to)
            if alias.status == "dropped":
                continue
            self._check(diffs, key, _v2(settings, key), v2_value(alias, rest, view))
        for name, value in (record.get("run") or {}).items():
            key = f"run.{name}"
            alias = self.table.lookup(task, key)
            if alias is None:
                diffs.append(Diff(key, "changed", value, "<no alias>"))
                continue
            if alias.to:
                covered.add(alias.to)
            self._check(diffs, key, value, v2_value(alias, "", view))
        samples = record.get("valve_s_for_ul")
        if samples:
            alias = self.table.lookup(task, "valve_s_for_ul")
            if alias is not None and alias.bind.get("samples"):
                got = v2_value(
                    Alias(
                        alias.key, alias.status, bind={"rule": alias.bind["samples"]}
                    ),
                    "",
                    view,
                )
                for k in sorted(
                    set(samples) | set(got if isinstance(got, Mapping) else {})
                ):
                    self._check(
                        diffs,
                        f"valve_s_for_ul[{k}]",
                        samples.get(k, ABSENT),
                        got.get(k, ABSENT),
                        abs_tol=VALVE_TOL_S,
                    )
        diffs += self._added(task, view, covered)
        self._unreached(task, view)
        return diffs

    def _check(
        self, diffs: list[Diff], key: str, v2: Any, v3: Any, abs_tol: float = 0.0
    ) -> None:
        if v2 is ABSENT and v3 is ABSENT:
            return
        if v2 is ABSENT:
            diffs.append(Diff(key, "added", None, v3))
        elif v3 is ABSENT:
            diffs.append(Diff(key, "missing", v2, None))
        elif abs_tol and isinstance(v2, float) and isinstance(v3, float):
            if abs(v2 - v3) > abs_tol:
                diffs.append(Diff(key, "changed", v2, v3))
        elif not same(v2, v3):
            diffs.append(Diff(key, "changed", v2, v3))

    def _added(self, task: str, view: RunView, covered: set[str]) -> list[Diff]:
        """Schema 3 values whose v2 key the record does not have."""
        out = []
        by_to: dict[str, list[Alias]] = defaultdict(list)
        for alias in self.table.entries(task).values():
            if (
                alias.status in ("moved", "renamed")
                and alias.to
                and alias.to.startswith("settings.")
            ):
                by_to[alias.to].append(alias)
        for to, aliases in by_to.items():
            if any(
                to == c or to.startswith(c + ".") or c.startswith(to + ".")
                for c in covered
            ):
                continue
            alias = aliases[0]
            value = v2_value(alias, "", view)
            if value is not ABSENT and "default" not in alias.raw:
                out.append(Diff(alias.key, "added", None, value))
        return out

    def _unreached(self, task: str, view: RunView) -> None:
        reach = self._reach(task)
        for path, value in leaves(view.settings):
            if value == {}:
                continue
            dotted = ".".join(path)
            if not reached(self.table, task, dotted, reach):
                self.report_unreached(task, dotted)

    def report_unreached(self, task: str, path: str) -> None:
        self._unreached_paths[task].add(path)

    def _reach(self, task: str) -> tuple[str, ...]:
        if task not in self._reach_cache:
            self._reach_cache[task] = alias_reach(self.table, task)
        return self._reach_cache[task]

    # ---------------------------------------------------------------- matching

    def match(self, combo: Mapping, diff: Diff) -> str | None:
        """Return the id of the expected difference that explains ``diff``."""
        for entry in self.expected:
            if diff.kind == "refused":
                refusal = entry.get("refusal")
                if not refusal or refusal != diff.key:
                    continue
                if entry.get("message") and entry["message"] not in str(diff.v3):
                    continue
            else:
                keys = entry.get("keys") or []
                base = diff.key.split("[", 1)[0]
                if diff.key not in keys and base not in keys:
                    continue
                if "rewrite" in entry and not (
                    diff.kind == "changed"
                    and same(rewrite(diff.v2, entry["rewrite"]), diff.v3)
                ):
                    continue
                if "values" in entry and not any(
                    same(pair.get("v2"), diff.v2) and same(pair.get("v3"), diff.v3)
                    for pair in entry["values"]
                ):
                    continue
            if entry.get("kinds") and diff.kind not in entry["kinds"]:
                continue
            if not _selected(entry.get("setups"), combo["setup"]):
                continue
            if not _selected(entry.get("tasks"), combo["task"]):
                continue
            if not _selected(entry.get("modes"), combo.get("mode") or NO_MODE):
                continue
            return str(entry.get("id"))
        return None

    def run(self, baseline: Path, limit: int | None = None) -> Report:
        report = Report()
        self._unreached_paths = report.unreached
        for _, record in iter_records(baseline):
            if limit is not None and report.records >= limit:
                break
            report.records += 1
            combo = record["combination"]
            status, diffs = self.compare(record)
            task = combo["task"]
            if status.startswith("skip:"):
                report.skipped[status[5:]] += 1
                report.per_task[task]["skipped"] += 1
                if "subject" in status:
                    report.skipped_subjects.add(combo["subject"])
                continue
            unexpected = []
            ids = set()
            for diff in diffs:
                matched = self.match(combo, diff)
                if matched:
                    ids.add(matched)
                else:
                    unexpected.append(diff)
            if unexpected:
                report.unexpected += 1
                report.per_task[task]["unexpected"] += 1
                for diff in unexpected:
                    self._group(report, combo, diff)
            elif diffs:
                report.expected += 1
                report.per_task[task]["expected"] += 1
                for i in ids:
                    report.expected_by_id[i] += 1
            else:
                report.equal += 1
                report.per_task[task]["equal"] += 1
        return report

    def _group(self, report: Report, combo: Mapping, diff: Diff) -> None:
        msg = _short(diff.v3) if diff.kind == "refused" else ""
        key = (combo["task"], diff.key, diff.kind, msg)
        group = report.groups.setdefault(
            key, {"count": 0, "setups": Counter(), "samples": []}
        )
        group["count"] += 1
        group["setups"][combo["setup"]] += 1
        if len(group["samples"]) < SAMPLES_PER_GROUP:
            group["samples"].append({**combo, "v2": diff.v2, "v3": diff.v3})


def present_rule(bridge: Equivalence, task: str, mode: str | None, run: Any) -> Any:
    """v2's rule for which keys a run's settings hold (``present`` of
    :func:`~.view.v2_task_settings`), as ``msw run`` applies it: a key the package
    declares (its defaults or the mode's block), a procedure's flat setting, or a
    schema 3 value some config level sets (not only the package defaults). Keys
    the v2 runner injects (``derived-at-bind``) are left to the run."""
    pkg = bridge.packages[task]
    entries = bridge.table.entries(task)
    set_by_config = [
        pointer
        for pointer, source in run.provenance.items()
        if source.level != "defaults"
    ]

    def present(key: str, alias: Alias) -> bool:
        if pkg.declares(key, mode):
            return True
        if alias.status == "derived-at-bind":
            return False  # v2 code injects these, or the package declares them
        if alias.to and alias.to.startswith("procedures."):
            # a procedure's flat setting: its value at any level (a preset, -ts),
            # else its bind rule (a flush without a valve list: the box's valves)
            return True
        if not alias.to or not alias.to.startswith("settings."):
            return False
        if any(
            other != key and a.to == alias.to and pkg.declares(other, mode)
            for other, a in entries.items()
        ):
            return False  # the package names this value under another key
        pointer = "/" + alias.to.replace(".", "/")
        return any(p == pointer or p.startswith(pointer + "/") for p in set_by_config)

    return present


def _dotted(settings: Mapping[str, Any], prefix: str = "") -> set[str]:
    """Every key of task settings and of their nested mappings, dotted; a flat
    ``settings.*`` key stays whole."""
    out: set[str] = set()
    for key, value in settings.items():
        name = f"{prefix}{key}"
        out.add(name)
        if isinstance(value, Mapping) and not str(key).startswith("settings."):
            out |= _dotted(value, name + ".")
    return out


REWRITE_KEYS = frozenset({"from", "prefix", "to", "field"})


def check_rewrite(entry: Mapping) -> None:
    """Refuse an ``expected_differences`` entry's malformed ``rewrite`` rules or
    ``values`` pairs.

    Raises:
        ValueError: a rule is not a mapping, has unknown keys, or has not exactly
            one of ``from`` and ``prefix`` and a string ``to``; ``values`` is not a
            non-empty list of ``{v2, v3}`` mappings.
    """
    pairs = entry.get("values")
    if pairs is not None and (
        not isinstance(pairs, list)
        or not pairs
        or any(not isinstance(p, Mapping) or set(p) != {"v2", "v3"} for p in pairs)
    ):
        raise ValueError(
            f"expected_differences {entry.get('id')!r}: values is a non-empty list "
            "of {v2: ..., v3: ...}"
        )
    rules = entry.get("rewrite")
    if rules is None:
        return
    where = f"expected_differences {entry.get('id')!r}: rewrite"
    if not isinstance(rules, list) or not rules:
        raise ValueError(f"{where}: a non-empty list of rules")
    for rule in rules:
        if not isinstance(rule, Mapping):
            raise ValueError(f"{where}: rule {rule!r} is not a mapping")
        unknown = set(rule) - REWRITE_KEYS
        if unknown:
            raise ValueError(f"{where}: unknown keys {sorted(unknown)} in {rule!r}")
        if ("from" in rule) == ("prefix" in rule) or not isinstance(
            rule.get("to"), str
        ):
            raise ValueError(
                f"{where}: {rule!r} needs one of from/prefix and a string to"
            )


def rewrite(value: Any, rules: Sequence[Mapping], field: str | None = None) -> Any:
    """``value`` with every string the rules match rewritten (see the module doc).

    ``field`` is the mapping key the value is held under, if any.
    """
    if isinstance(value, Mapping):
        return {k: rewrite(v, rules, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [rewrite(v, rules, field) for v in value]
    if not isinstance(value, str):
        return value
    for rule in rules:
        if "field" in rule and rule["field"] != field:
            continue
        if "from" in rule and value == rule["from"]:
            return rule["to"]
        if "prefix" in rule and value.startswith(rule["prefix"]):
            return rule["to"] + value[len(rule["prefix"]) :]
    return value


def _selected(spec: Any, value: str) -> bool:
    if spec is None or spec == "all":
        return True
    if isinstance(spec, Mapping):
        return value not in (spec.get("except") or [])
    return value in spec


def _v2(settings: Mapping, key: str) -> Any:
    if key in settings:
        return settings[key]
    return get(settings, key.split("."))


def _short(value: Any, limit: int = 160) -> str:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, default=str)
    )
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def render_report(
    report: Report, title: str, extra: Mapping[str, Any] | None = None
) -> str:
    """The report as Markdown."""
    lines = [f"# {title}", ""]
    for key, value in (extra or {}).items():
        lines.append(f"- {key}: {value}")
    compared = report.equal + report.expected + report.unexpected
    lines += [
        "",
        "## Counts",
        "",
        "| | records |",
        "|---|---|",
        f"| baseline records | {report.records} |",
        f"| compared | {compared} |",
        f"| equal | {report.equal} |",
        f"| expected differences only | {report.expected} |",
        f"| unexpected differences | {report.unexpected} |",
    ]
    for why, n in sorted(report.skipped.items()):
        lines.append(f"| skipped: {why} | {n} |")
    lines += [
        "",
        "## Per task",
        "",
        "| task | equal | expected | unexpected | skipped |",
        "|---|---|---|---|---|",
    ]
    for task, c in sorted(report.per_task.items()):
        lines.append(
            f"| {task} | {c['equal']} | {c['expected']} | {c['unexpected']} | {c['skipped']} |"
        )
    lines += ["", "## Expected differences (records per map entry)", ""]
    if report.expected_by_id:
        lines += [f"- `{i}`: {n}" for i, n in sorted(report.expected_by_id.items())]
    else:
        lines.append("none")
    lines += ["", "## Unexpected differences", ""]
    if not report.groups:
        lines.append("none")
    groups = sorted(report.groups.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    for (task, key, kind, msg), group in groups:
        setups = ", ".join(f"{s} {n}" for s, n in sorted(group["setups"].items()))
        lines += [
            "",
            f"### {task}: `{key}` {kind} ({group['count']} records)",
            "",
            f"Setups: {setups}",
        ]
        if msg:
            lines += ["", f"Error: {msg}"]
        for sample in group["samples"]:
            where = f"{sample['setup']} / {sample['subject']} / mode {sample['mode'] or '-'}"
            if kind == "refused":
                lines.append(f"- {where}")
            else:
                lines.append(
                    f"- {where}: v2 `{_short(sample['v2'])}`, v3 `{_short(sample['v3'])}`"
                )
    lines += ["", "## Schema 3 settings no alias reaches", ""]
    if not report.unreached:
        lines.append("none")
    for task, paths in sorted(report.unreached.items()):
        lines.append(f"- {task}: " + ", ".join(f"`{p}`" for p in sorted(paths)))
    if report.skipped_subjects:
        lines += ["", "## Subjects not compared", ""]
        lines.append(", ".join(sorted(report.skipped_subjects)))
    return "\n".join(lines) + "\n"
