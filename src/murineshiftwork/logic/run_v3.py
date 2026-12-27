"""Run a schema 3 config with today's runner.

The task packages still read v2 task settings (flat keys such as ``N_FLUSH_CYCLES``),
and the runner still takes a v2 setup. Until they read a bound run directly, a schema
3 run goes through the migration's alias table backwards, the path the equivalence
check proves on every baseline combination:

1. **Resolve** with :class:`~murineshiftwork.logic.migrate.equivalence.Equivalence`:
   the tree (plus extra files), the task package's level 0 and modes through the
   alias table, as the equivalence check resolves.
2. **Bind** on this host (:func:`~murineshiftwork.logic.bind.bind`).
3. **Translate** the bound run into the runner's input: the v2 task settings
   (:func:`v2_task_settings`, holding exactly the keys v2 would have had: the ones
   the package declares for the run, and the ones a config level set), and a v2
   ``SetupConfig`` built from the bound devices, box and cameras. The v2 code then
   derives ports, stage, scale and camera arguments from that setup as it always
   has; valve open times come from the bound fits. A value under
   ``settings.tasks.<task>`` (or the procedure's ``settings.procedures.<p>``) that
   the table cannot carry back refuses the run (:func:`unmapped_settings`): the
   task would never see it, while ``run.json`` would record it as in force.
4. **Hooks** are named in schema 3 (``settings.hooks.<name>``) and found through the
   ``msw.hooks`` entry point group; ``enabled: false`` leaves one out.
5. **Run-level settings (``-ts``):** ``-ts KEY=VALUE`` takes the v2 flat keys the
   task reads, typed as v2 types them. The keys are converted through the alias
   table exactly as the package's defaults are (:func:`run_overrides`) and become the
   request's ``overrides``: the run level, above every config level, with provenance
   ``run`` in ``run.json``. A key the table does not alias, or one with no config
   leaf (derived at bind, dropped), is refused: it has no schema 3 meaning to set.
6. **Records:** the runner writes ``<base>.msw.run.json`` and
   ``<base>.msw.bound.json`` once the acquisition folder exists, and the session
   YAML gets the ``config`` block with their hashes.

The map and alias table are the config repo's (``migrate/v3``), passed by path.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Final

import yaml

logger = logging.getLogger(__name__)

HOOK_GROUP: Final = "msw.hooks"
"""Entry point group: hook name (``settings.hooks.<name>``) to its hook class."""

PHASES: Final = {"pre_task": "pre_task", "post_task": "post_task"}

#: run keys of the v2 runner a schema 3 run fills from its bound devices
_SERIAL_ROLES: Final = ("bpod", "pulsepal", "scale", "stage")


class RunV3Error(Exception):
    """The schema 3 run cannot be prepared."""


@dataclass
class PreparedRun:
    """A resolved and bound schema 3 run, and the runner's input built from it."""

    request: Any
    run: Any
    bound: Any
    settings: dict[str, Any]
    setup: Any
    hooks: dict[str, dict[str, Any]] = field(default_factory=dict)
    data_dir: str = ""
    """Where the session's data goes, and what chose it (``data_from``)."""
    data_from: str = ""
    config_root: str = ""
    """The tree the run was resolved from, where its state is applied."""
    migrate: dict[str, Any] = field(default_factory=dict)
    """The map and alias table that translated the run: path and content hashes."""
    state_dirty: bool | None = None
    """Whether the tree's ``state/`` differed from its revision (None outside git)."""


def data_dir(bound: Any, out_path: str = "") -> tuple[str, str]:
    """Where a run's data goes on this host, and what chose it.

    ``-o`` first (made absolute, as the record must name the folder whatever the
    working dir), then the host's ``paths.data`` (the host file, or ``--host-set``),
    then the v2 chain (``MSW_DATA_DIR``, the v2 machine file), named ``v2 default``.
    ``msw run`` and ``msw cameras check/reset`` use the same order, so the camera
    configs a check writes go where the run's do.
    """
    if out_path:
        return str(Path(out_path).expanduser().resolve()), "-o"
    if bound.paths.get("data"):
        origin = "--host-set" if "paths.data" in bound.host_set else "host"
        return bound.paths["data"], origin
    from murineshiftwork.logic.machine_config import resolve_data_dir

    return resolve_data_dir(), "v2 default"


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _file_ref(path: Path) -> Any:
    """A ``--v3-file`` as the request records it: as given, with its hash."""
    from murineshiftwork.config.request import FileRef

    return FileRef(path=str(path), sha256=_sha256(path.read_bytes()))


STATE_DIR: Final = "state"
"""The tree's directory of state files, written by runs (``logic/state_v3.py``)."""


def _git_dirty(root: Path, *pathspec: str) -> bool:
    import subprocess

    return bool(
        subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--", *pathspec],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
    )


def tree_source(root: Path) -> Any:
    """The tree's ``RunSource``: git revision and whether anything under ``root``
    other than ``state/`` differs from it (untracked files included). ``state/``
    changes with every run that records state, so it would mark nearly every run
    dirty; :func:`state_dirty` reports it, and the run carries ``state_revision``.
    Outside git, a plain directory with neither."""
    import subprocess

    from murineshiftwork.config import RunSource

    try:
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
        dirty = _git_dirty(root, ".", f":(exclude){STATE_DIR}")
    except (OSError, subprocess.SubprocessError):
        return RunSource(kind="dir")
    return RunSource(kind="git", revision=revision, dirty=dirty)


def state_dirty(root: Path) -> bool | None:
    """Whether the tree's ``state/`` differs from its git revision; None outside git."""
    import subprocess

    try:
        return _git_dirty(root, STATE_DIR)
    except (OSError, subprocess.SubprocessError):
        return None


class V3Config:
    """A schema 3 tree with the migration map and alias table that run it.

    Args:
        root: the schema 3 config tree.
        migrate_dir: directory holding ``map.yaml`` and ``aliases.yaml``.
        extra_files: files merged after the tree, in order.
        task_dirs: extra directories of ``<task>/task.yaml`` (before installed ones).
    """

    def __init__(
        self,
        root: str | Path,
        migrate_dir: str | Path,
        extra_files: Sequence[str | Path] = (),
        task_dirs: Sequence[str | Path] = (),
    ) -> None:
        from murineshiftwork.logic.migrate import equivalence as eq

        if not (Path(root) / "setups").is_dir():
            raise RunV3Error(f"{root} is not a schema 3 config tree (no setups/)")
        for extra in extra_files:
            if not Path(extra).is_file():
                raise RunV3Error(f"{extra} not found (--v3-file)")
        migrate = Path(migrate_dir)
        for name in ("map.yaml", "aliases.yaml"):
            if not (migrate / name).is_file():
                raise RunV3Error(f"{migrate / name} not found (--v3-migrate)")
        texts = {n: (migrate / n).read_bytes() for n in ("map.yaml", "aliases.yaml")}
        map_data = yaml.safe_load(texts["map.yaml"].decode("utf-8-sig")) or {}
        aliases = yaml.safe_load(texts["aliases.yaml"].decode("utf-8-sig")) or {}
        self.root = Path(root)
        self.migrate = {
            "path": str(migrate.resolve()),
            "map_sha256": _sha256(texts["map.yaml"]),
            "aliases_sha256": _sha256(texts["aliases.yaml"]),
        }
        self.files = tuple(_file_ref(Path(p)) for p in extra_files)
        self.bridge = eq.Equivalence(
            self.root,
            map_data,
            aliases,
            eq.find_task_dirs([Path(p) for p in task_dirs]),
            extra_files=[Path(p) for p in extra_files],
            source=tree_source(self.root),
            labelled=True,
        )
        self.state_dirty = state_dirty(self.root)

    def prepare(
        self,
        setup: str,
        subject: str,
        task: str,
        mode: str | None = None,
        *,
        host: Any = None,
        simulate: bool = False,
        now: datetime | None = None,
        task_settings: Sequence[str] = (),
        host_set: Sequence[str] = (),
    ) -> PreparedRun:
        """Resolve, bind and translate one run.

        ``task_settings`` are ``-ts`` strings (:func:`run_overrides`); ``host_set``
        are ``--host-set`` strings, merged over the host file for this run.

        Raises:
            RunV3Error: the combination is not in the tree, or a hook is unknown.
            ConfigError: the tree refuses the run.
            BindError: this host cannot run it.
        """
        from murineshiftwork.config.frozen import thaw

        from murineshiftwork.logic.bind import bind
        from murineshiftwork.logic.migrate.view import RunView, v2_task_settings

        combo = {"setup": setup, "subject": subject, "task": task, "mode": mode}
        why = self.bridge.skip_reason(combo)
        if why:
            raise RunV3Error(f"{setup}/{subject}/{task}: {why}")
        if not self.bridge.packages[task].found:
            logger.warning("%s: no package task.yaml found; level 0 is empty", task)
        # only this run's package: another task's package does not stop it
        if self.bridge.packages[task].problems:
            raise RunV3Error(
                "task package: " + "; ".join(self.bridge.packages[task].problems)
            )
        overrides = run_overrides(self.bridge.table, task, task_settings)
        request = self.bridge.request(combo, overrides=overrides, files=self.files)
        run = self.bridge.resolve_combo(combo, request=request)
        _refuse_unmapped(self.bridge.table, task, run)
        bound = bind(run, host, simulate=simulate, now=now, host_set=host_set)
        pkg = self.bridge.packages[task]
        host_paths = {"config": str(self.root), **bound.paths}
        view = RunView(
            task=task,
            settings=bound.settings,
            requires=tuple(run.requires),
            uses=thaw(run.uses),
            devices=bound.devices,
            boxes=bound.boxes,
            host_paths=host_paths,
            package={"session_type": pkg.session_type, "version": pkg.version},
            procedure=self.bridge.table.procedure(task),
        )
        settings = v2_task_settings(
            self.bridge.table, view, self._present(task, mode, run)
        )
        hooks = _hooks(bound.settings.get("hooks") or {})
        setup_config = _v2_setup(setup, bound, view, hooks)
        return PreparedRun(
            request,
            run,
            bound,
            settings,
            setup_config,
            hooks,
            config_root=str(self.root),
            migrate=dict(self.migrate),
            state_dirty=self.state_dirty,
        )

    def setup_camera_groups(
        self, setup: str, *, host: Any = None, host_set: Sequence[str] = ()
    ) -> list[Any]:
        """The v2 camera groups of every camera ``setup`` uses, whatever the task
        (:meth:`setup_check`)."""
        return self.setup_check(setup, host=host, host_set=host_set)[0]

    def setup_check(
        self, setup: str, *, host: Any = None, host_set: Sequence[str] = ()
    ) -> tuple[list[Any], Any]:
        """The v2 camera groups of every camera ``setup`` uses, and the bound run.

        Resolves a check run of the setup (machine and setup levels only, so no
        task, subject or ``by_task`` choice of cameras) and binds it without ports:
        ``msw cameras reset`` needs each group's backend and units, not a session;
        the bound run gives this host's paths (the data dir).

        Raises:
            RunV3Error: the setup is not in the tree.
            ConfigError: the tree refuses the setup.
            BindError: this host cannot bind it (another machine's setup).
        """
        from murineshiftwork.config import RunRequest, resolve
        from murineshiftwork.config.frozen import thaw

        from murineshiftwork.logic.bind import bind
        from murineshiftwork.logic.migrate.view import RunView, v2_camera_groups

        if not (self.root / "setups" / f"{setup}.yaml").is_file():
            raise RunV3Error(f"no setup {setup!r} in {self.root / 'setups'}")
        run = resolve(
            self.bridge.document,
            RunRequest.check_run(setup),
            load_reference=self.bridge.load_reference,
            claims=self.bridge.claims,
        ).run
        bound = bind(run, host, simulate=True, host_set=host_set)
        view = RunView(
            task="",
            settings=bound.settings,
            requires=tuple(run.requires),
            uses=thaw(run.uses),
            devices=bound.devices,
            boxes=bound.boxes,
            host_paths={"config": str(self.root), **bound.paths},
            package={},
            procedure=None,
        )
        return v2_camera_groups(view), bound

    def _present(self, task: str, mode: str | None, run: Any) -> Any:
        """v2's rule for which keys a run's settings hold."""
        pkg = self.bridge.packages[task]
        entries = self.bridge.table.entries(task)
        set_by_config = [
            pointer
            for pointer, source in run.provenance.items()
            if source.level != "defaults"
        ]

        def present(key: str, alias: Any) -> bool:
            if pkg.declares(key, mode):
                return True
            if alias.status == "derived-at-bind":
                return False  # v2 code injects these, or the package declares them
            if not alias.to or not alias.to.startswith("settings."):
                return False
            if any(
                other != key and a.to == alias.to and pkg.declares(other, mode)
                for other, a in entries.items()
            ):
                return False  # the package names this value under another key
            pointer = "/" + alias.to.replace(".", "/")
            return any(
                p == pointer or p.startswith(pointer + "/") for p in set_by_config
            )

        return present


def unmapped_settings(table: Any, task: str, run: Any) -> list[str]:
    """The run's settings of ``task`` (``settings.tasks.<task>``, or its procedure's
    ``settings.procedures.<p>``) that the alias table cannot carry to the v2 task
    (for a procedure: to any task of the procedure).

    The task reads v2 keys only, so such a value would be recorded in ``run.json``
    as in force while the task never sees it (a typo, or a key the table does not
    know yet). Each line names the key, where it was set, and the nearest key the
    table does map.
    """
    from murineshiftwork.config.frozen import thaw

    from murineshiftwork.logic.migrate.equivalence import alias_reach, reached
    from murineshiftwork.logic.migrate.tree import leaves

    procedure = table.procedure(task)
    scope = f"procedures.{procedure}" if procedure else f"tasks.{task}"
    # a procedure's settings serve every task of the procedure
    readers = (
        [t for t in table.tasks() if table.procedure(t) == procedure]
        if procedure
        else [task]
    )
    reaches = {t: alias_reach(table, t) for t in readers}
    known = sorted(
        {
            r.removeprefix(scope + ".")
            for reach in reaches.values()
            for r in reach
            if r.startswith(scope + ".")
        }
        | {
            k
            for t in readers
            for k, a in table.entries(t).items()
            if a.status != "dropped"
        }
    )
    block: Any = thaw(run.settings) or {}
    for part in scope.split("."):
        block = block.get(part) if isinstance(block, Mapping) else None
    out = []
    for path, value in leaves(block or {}, tuple(scope.split("."))):
        dotted = ".".join(path)
        if value == {} or any(
            reached(table, t, dotted, reach) for t, reach in reaches.items()
        ):
            continue
        rest = dotted.removeprefix(scope + ".")
        out.append(
            f"settings.{dotted} ({_where(run.provenance, dotted)}): "
            f"no alias for {task}{_nearest(rest, known)}"
        )
    return out


def _where(provenance: Mapping[str, Any], dotted: str) -> str:
    source = provenance.get("/settings/" + dotted.replace(".", "/"))
    if source is None:
        return "?"
    origin = source.file or source.origin or source.level or "?"
    return f"{origin}:{source.line}" if source.line else str(origin)


def _refuse_unmapped(table: Any, task: str, run: Any) -> None:
    problems = unmapped_settings(table, task, run)
    if problems:
        raise RunV3Error(
            "settings refused under --v3 (the task would not see them): "
            + "; ".join(problems)
        )


def run_overrides(table: Any, task: str, items: Sequence[str]) -> dict[str, Any]:
    """Return ``-ts KEY=VALUE`` strings as run-level settings of ``task``.

    Values are typed as v2 types ``-ts`` (``parse_key_value_list``); dotted keys
    nest. The block is converted with ``convert_block``, as the package's defaults
    are, so a key lands where the same key of ``task.yaml`` lands, in the same unit.

    Raises:
        RunV3Error: a key the alias table does not name, one with no config leaf
            (derived at bind, dropped), or keys that overlap (``a=1 a.b=2``).
    """
    from murineshiftwork.logic.migrate.tree import convert_block
    from murineshiftwork.logic.task_settings import parse_key_value_list

    flat = parse_key_value_list(list(items))
    if not flat:
        return {}
    block: dict[str, Any] = {}
    for key, value in flat.items():
        *parents, leaf = key.split(".")
        node = block
        for part in parents:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise RunV3Error(f"-ts {key}: overlaps another -ts key")
        if leaf in node:
            raise RunV3Error(f"-ts {key}: overlaps another -ts key")
        node[leaf] = value
    conv = convert_block(table, task, block)
    known = sorted(k for k, a in table.entries(task).items() if a.status != "dropped")
    problems = [f"{k}: no alias for {task}{_nearest(k, known)}" for k in conv.unaliased]
    problems += [
        f"{k}: derived at bind from {', '.join(a.raw.get('from') or ['the host'])}; "
        "set that in the config tree"
        for k, (a, _) in conv.derived.items()
    ]
    problems += [
        f"{k}: not carried to schema 3 ({a.raw.get('reason', 'dropped')})"
        for k, a in conv.dropped.items()
    ]
    if conv.task_meta:
        problems += [
            f"{k}: task metadata, not a setting"
            for k in flat
            if (hit := table.lookup_prefix(task, k))
            and str(hit[0].to or "").startswith("task.")
        ]
    if problems:
        raise RunV3Error("-ts refused under --v3: " + "; ".join(problems))
    procedure = table.procedure(task)
    if procedure:
        return {"procedures": {procedure: conv.procedure}} if conv.procedure else {}
    return conv.settings


def _nearest(key: str, known: Sequence[str]) -> str:
    import difflib

    close = difflib.get_close_matches(key, known, n=1, cutoff=0.6)
    return f"; nearest: {close[0]}" if close else ""


def _hooks(blocks: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Enabled hooks by name: ``{"phases", "path", "settings"}``.

    ``phase`` is one phase or a list; a hook listed for both runs at the start and at
    the end of the session.

    Raises:
        RunV3Error: a hook has no ``msw.hooks`` entry point, or an unknown phase.
    """
    found = {ep.name: ep for ep in entry_points(group=HOOK_GROUP)}
    out: dict[str, dict[str, Any]] = {}
    for name, block in sorted(blocks.items()):
        block = dict(block or {})
        if block.get("enabled") is False:
            continue
        phase = block.get("phase")
        phases = tuple(phase) if isinstance(phase, list) else (phase,)
        if not phases or any(p not in PHASES for p in phases):
            raise RunV3Error(
                f"settings.hooks.{name}: phase {phase!r}, not one of {sorted(PHASES)}"
            )
        ep = found.get(name)
        if ep is None:
            raise RunV3Error(
                f"settings.hooks.{name}: no installed package registers the hook "
                f"(entry point group {HOOK_GROUP})"
            )
        cls = ep.load()
        out[name] = {
            "phases": phases,
            "path": f"{cls.__module__}.{cls.__qualname__}",
            "settings": {
                k: v for k, v in block.items() if k not in ("phase", "enabled")
            },
        }
    return out


def _v2_setup(name: str, bound: Any, view: Any, hooks: Mapping[str, Any]) -> Any:
    """The v2 ``SetupConfig`` the runner takes, from the bound run."""
    from murineshiftwork.logic.config.models import SetupConfig
    from murineshiftwork.logic.migrate.view import v2_camera_groups

    devices: dict[str, Any] = {}
    for role in _SERIAL_ROLES:
        device_name = bound.run.uses.get(role)
        if device_name is None:
            continue
        device = {
            k: v
            for k, v in bound.devices[device_name].items()
            if k not in ("id", "port", "port_by_path")
        }
        devices[role] = {**device, "port": bound.ports[role]}
    box_name = bound.run.uses.get("box")
    box = bound.boxes.get(box_name, {}) if box_name else {}
    calibrations: dict[str, Any] = {}
    for number, valve in (box.get("valves") or {}).items():
        cal = (valve or {}).get("calibration")
        if cal:
            calibrations[str(number)] = {
                "updated": _v2_time(cal.get("measured_at")),
                "points": [[p["open_s"], p["volume_ul"]] for p in cal["points"]],
                "fit_model": (cal.get("fit") or {}).get("model", "exponential"),
            }
    policy = bound.settings.get("calibration_policy") or {}
    failure = (bound.settings.get("cameras") or {}).get("failure")
    return SetupConfig(
        name=name,
        devices=devices,
        cameras=v2_camera_groups(view),
        camera_failure=failure or "raise",
        calibrations={
            "bpod_valve": calibrations,
            **(
                {"stale_days": policy["stale_days"]} if policy.get("stale_days") else {}
            ),
        },
        hooks={
            phase: [h["path"] for h in hooks.values() if phase in h["phases"]]
            for phase in PHASES
        },
        open_ephys_url=str((bound.services.get("openephys") or {}).get("url") or ""),
    )


def _v2_time(value: Any) -> str:
    """A calibration time as v2 wrote it: local time without a zone."""
    if not value:
        return ""
    moment = (
        value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    )
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment.isoformat(timespec="seconds")


def config_block(prepared: PreparedRun, bound_sha256: str) -> dict[str, Any]:
    """The session YAML's ``config`` block."""
    run = prepared.run
    return {
        "schema_version": 3,
        "payload_version": run.schema_version,
        "payload_sha256": run.payload_sha256,
        "bound_sha256": bound_sha256,
        "source": {
            **run.source.model_dump(mode="json", exclude_none=True),
            **(
                {"state_dirty": prepared.state_dirty}
                if prepared.state_dirty is not None
                else {}
            ),
        },
        "resolved_by": run.resolved_by,
        "run_id": str(run.run_id),
        "data_dir": {"path": prepared.data_dir, "from": prepared.data_from},
        "files": [f.model_dump(mode="json") for f in prepared.request.files],
        "migrate": prepared.migrate,
    }


def write_records(prepared: PreparedRun, session_dir: str, basename: str) -> dict:
    """Write ``run.json`` and ``bound.json``; return the session YAML's ``config``."""
    from murineshiftwork.output import FilesConnector
    from murineshiftwork.session_model import RunRecord

    connector = FilesConnector(session_dir, basename)
    connector.store_run(RunRecord(request=prepared.request, resolved=prepared.run))
    record = prepared.bound.to_record(bound_at=datetime.now(UTC))
    connector.store_bound(record)
    logging.info(
        "Schema 3 run records: %s", ", ".join(sorted(connector.files.values()))
    )
    return config_block(prepared, record.sha256())
