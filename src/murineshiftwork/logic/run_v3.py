"""Run a schema 3 config with today's runner.

The task packages still read v2 task settings (flat keys such as ``N_FLUSH_CYCLES``),
and the runner still takes a v2 setup. Until they read a bound run directly, a schema
3 run goes through the migration's alias table backwards, the path the equivalence
check proves on every baseline combination:

1. **Load** the master document (``load_layered``): the config tree's files and the
   run's ``-f`` files, or the ``-f`` files alone with no tree. Every
   file is read and indexed by name; the run's arguments select the setup, subject,
   task and mode by name, whichever file defines them. ``-f`` files follow the tree
   files in command-line order: they may define any owner, override what the tree
   wrote (the replaced value is kept for provenance), hold the ``run:`` section, and
   carry the subject's state. A file a device references (a camera config) is read
   relative to the file that names it.
2. **Resolve** by the run's level order (``resolve_layered``) with the task package's
   level 0, modes, presets, ``requires`` and version as resolve inputs, and the host's
   machine, which must be the setup's (:class:`~.migrate.equivalence.Equivalence`).
   The essential parameters a later level overrode are printed at the start of the
   run and recorded in ``run.json`` (``overrides``).
3. **Bind** on this host (:func:`~murineshiftwork.logic.bind.bind`).
4. **Translate** the bound run into the runner's input: the v2 task settings
   (:func:`v2_task_settings`, holding exactly the keys v2 would have had: the ones
   the package declares for the run, and the ones a config level set), and a v2
   ``SetupConfig`` built from the bound devices, box and cameras. The v2 code then
   derives ports, stage, scale and camera arguments from that setup as it always
   has; valve open times come from the bound fits. A value under
   ``settings.tasks.<task>`` (or the procedure's ``settings.procedures.<p>``) that
   the table cannot carry back refuses the run (:func:`unmapped_settings`): the
   task would never see it, while ``run.json`` would record it as in force.
5. **Hooks** are named in schema 3 (``settings.hooks.<name>``) and found through the
   ``msw.hooks`` entry point group; ``enabled: false`` leaves one out.
6. **Run-level settings (``-ts``)** are values of this run, above every config
   level, recorded in ``run.json`` (``request.sets``, provenance ``cli:--set``)
   (:func:`task_settings_request`). A key is a schema 3 settings path
   (``barcode.bit_duration_s``, a task's own ``reward.amount``) or a v2 key of the
   task the alias table names (``reward_amount_ul``), converted as the package's
   defaults are. A v2 key the table derives at bind or dropped is refused.
7. **State write-back** (``state_write``): ``tree`` applies the run's state
   updates to the config tree's ``state/`` under its lock; ``return`` writes
   nothing on disk and the session's result carries the updated state document and
   its revision (:func:`state_write_target`).
8. **Records:** the runner writes ``<base>.msw.run.json`` and
   ``<base>.msw.bound.json`` once the acquisition folder exists, and the session
   YAML gets the ``config`` block with their hashes.

The alias table and the map ship inside the tree (``.msw/``); a run from files alone
takes them from its ``-f`` files (:mod:`~murineshiftwork.logic.config_source`).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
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


class SeveralNamespacesError(RunV3Error):
    """The tree's machines and setups name more than one namespace, and a command
    without a setup was not told which one (``--namespace``)."""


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
    """The tree the run's state is applied to: the config tree under
    ``state_write: tree``, else empty."""
    tree: str = ""
    """The config tree the run was resolved from; empty for a run from files."""
    migrate: dict[str, Any] = field(default_factory=dict)
    """The map and alias table that translated the run: path and content hashes."""
    state_dirty: bool | None = None
    """Whether the tree's ``state/`` differed from its revision (None outside git)."""
    overrides: tuple[Any, ...] = ()
    """Essential parameters a later level overrode (``Resolution.overrides``)."""
    state_write: str | None = None
    """Where the run's state updates (subject state, valve calibrations) go:
    ``tree`` or ``return``."""
    state_write_from: str = ""
    """What chose ``state_write``: ``default``, ``host policy``, ``--state-to``,
    ``request``."""
    state_source: str | None = None
    """The file or entry the subject's state came from."""
    document: Any = None
    """The loaded config document, whose state a ``return`` run applies to."""
    prechecks: Any = None
    """The run's prechecks (:class:`~murineshiftwork.logic.prechecks.PrecheckReport`),
    recorded in ``run.json``."""
    reach_services: bool = True
    """Whether the run's hooks get the machine's services (a LabWatch push): a
    simulated run reaches none unless ``--push``."""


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
    """An ``-f`` file as the request records it: as given, with its hash."""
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


STATE_WRITE: Final = ("tree", "return")
"""Where a run's state updates go (``state_write``)."""


def state_write_target(
    *,
    has_tree: bool,
    policy: str | None = None,
    cli: str | None = None,
    request: bool = False,
) -> tuple[str, str]:
    """Where a run's state updates go, and what chose it.

    A request (an agent's run) always returns its state. Otherwise ``--state-to``
    wins, then the host file's ``policy.state_write``, then the default: ``tree``
    when the run has a config tree, else ``return``.

    Raises:
        RunV3Error: ``tree`` for a run without a config tree.
    """
    if request:
        return "return", "request"
    if cli:
        target, why = cli, "--state-to"
    elif policy:
        target, why = policy, "host policy"
    else:
        target, why = ("tree" if has_tree else "return"), "default"
    if target not in STATE_WRITE:
        raise RunV3Error(f"state_write {target!r}: one of {list(STATE_WRITE)}")
    if target == "tree" and not has_tree:
        raise RunV3Error(
            f"state_write tree ({why}) needs a config tree (-cd DIR) to write "
            "state into; this run has none (use --state-to return)"
        )
    return target, why


class V3Config:
    """A schema 3 master document with the migration map and alias table that run it.

    Args:
        root: the schema 3 config tree; ``None`` (or ``""``) for a run from
            ``extra_files`` alone.
        extra_files: the run's ``-f`` config files, loaded after the tree, in order.
        task_dirs: extra directories of ``<task>/task.v3.yaml`` (before installed
            ones).
        aliases: the alias table file; ``None`` for none (a config check that
            translates no task).
        map_file: the migration map file; ``None`` for none.

    :func:`~murineshiftwork.logic.config_source.config_source` finds the tree, the
    files, the alias table and the map from a command's arguments.
    """

    #: the ``run`` a bundle was made for (setup, task, subject, mode); ``None`` when
    #: the config is not a bundle
    bundle_run: dict[str, Any] | None = None
    #: the bundle read back (``logic.bundle.Bundle``); ``None`` when not a bundle
    bundle: Any = None

    def __init__(
        self,
        root: str | Path | None,
        extra_files: Sequence[str | Path] = (),
        task_dirs: Sequence[str | Path] = (),
        *,
        aliases: str | Path | None = None,
        map_file: str | Path | None = None,
    ) -> None:
        from murineshiftwork.config import RunSource

        from murineshiftwork.logic.migrate import equivalence as eq

        tree = Path(root) if root else None
        if tree is not None and not (tree / "setups").is_dir():
            raise RunV3Error(f"{root} is not a schema 3 config tree (no setups/)")
        if tree is None and not extra_files:
            raise RunV3Error(
                "no config: give the config tree (-cd DIR) or the run's files (-f FILE)"
            )
        for extra in extra_files:
            if not Path(extra).is_file():
                raise RunV3Error(f"-f {extra}: file not found")
        texts: dict[str, bytes] = {}
        for key, path in (("map.yaml", map_file), ("aliases.yaml", aliases)):
            texts[key] = Path(path).read_bytes() if path else b""
        map_data = yaml.safe_load(texts["map.yaml"].decode("utf-8-sig")) or {}
        alias_data = yaml.safe_load(texts["aliases.yaml"].decode("utf-8-sig")) or {}
        self.root = tree
        self.migrate = {
            "aliases": str(Path(aliases).resolve()) if aliases else None,
            "map": str(Path(map_file).resolve()) if map_file else None,
            "map_sha256": _sha256(texts["map.yaml"]) if map_file else None,
            "aliases_sha256": _sha256(texts["aliases.yaml"]) if aliases else None,
        }
        self.files = tuple(_file_ref(Path(p)) for p in extra_files)
        # a file reference is read relative to the file that names it (msw-io)
        self.bridge = eq.Equivalence(
            self.root,
            map_data,
            alias_data,
            eq.find_task_dirs([Path(p) for p in task_dirs]),
            extra_files=[Path(p) for p in extra_files],
            source=tree_source(self.root) if self.root else RunSource(kind="files"),
        )
        self.state_dirty = state_dirty(self.root) if self.root else None

    def namespace(self, setup: str) -> Any:
        """The namespace a run of ``setup`` uses (``config.layered_resolve.
        NamespaceChoice``): the setup's, else its machine's.

        Raises:
            RunV3Error: the setup is not in the config.
            ConfigError: neither names one, or it cannot be used; one line.
        """
        from murineshiftwork.config.layered_resolve import run_namespace

        if setup not in self.bridge.document.setups:
            raise RunV3Error(f"no setup {setup!r} in the config")
        return run_namespace(
            self.bridge.loaded,
            setup,
            load_reference=self.bridge.load_reference,
            builtins=getattr(self.bridge, "namespaces", None),
        )

    @classmethod
    def from_source(cls, source: Any, task_dirs: Sequence[str | Path] = ()) -> V3Config:
        """The config of a :class:`~murineshiftwork.logic.config_source.ConfigSource`."""
        if getattr(source, "bundle", None) is not None:
            return cls.from_bundle(source.bundle, task_dirs)
        return cls(
            source.root,
            source.files,
            task_dirs,
            aliases=source.aliases,
            map_file=source.map_file,
        )

    @classmethod
    def from_bundle(cls, path: Path, task_dirs: Sequence[str | Path] = ()) -> V3Config:
        """The config of a source bundle (:mod:`~murineshiftwork.logic.bundle`): no
        tree, its entries loaded as they are, its referenced files read from it.

        Raises:
            RunV3Error: the bundle cannot be read.
            ConfigError: an entry does not match its sha256, or the document is
                refused.
        """
        from murineshiftwork.config.layered import (
            bundle_reference_loader,
            load_bundle,
        )

        from murineshiftwork.logic.bundle import BundleError, read_bundle
        from murineshiftwork.logic.migrate import equivalence as eq

        try:
            bundle = read_bundle(Path(path))
        except (BundleError, OSError, yaml.YAMLError) as exc:
            raise RunV3Error(str(exc)) from exc
        loaded = load_bundle(bundle.entries, source=bundle.source)
        self = cls.__new__(cls)
        self.root = None
        where = str(Path(path).resolve())
        self.migrate = {
            "aliases": f"{where}#aliases",
            "map": f"{where}#map" if bundle.map_text else None,
            "map_sha256": _sha256(bundle.map_text) if bundle.map_text else None,
            "aliases_sha256": _sha256(bundle.aliases),
        }
        self.files = (_file_ref(Path(path)),)
        self.bridge = eq.Equivalence(
            None,
            yaml.safe_load(bundle.map_text.decode("utf-8-sig")) or {},
            yaml.safe_load(bundle.aliases.decode("utf-8-sig")) or {},
            eq.find_task_dirs([Path(p) for p in task_dirs]),
            loaded=loaded,
            load_reference=bundle_reference_loader(loaded.references or {}),
        )
        # a built-in namespace resolves to the spec the bundle carries
        self.bridge.namespaces = bundle.namespaces
        self.bundle_run = bundle.run or {}
        self.bundle = bundle
        self.state_dirty = None
        return self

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
        state_to: str | None = None,
        state_basis: str | None = None,
        request_entry: bool = False,
        secrets_for: Collection[str] | None = None,
    ) -> PreparedRun:
        """Resolve, bind and translate one run.

        ``task_settings`` are ``-ts`` strings (:func:`task_settings_request`);
        ``host_set`` are ``--host-set`` strings, merged over the host file for this
        run. ``state_to`` is ``--state-to``, ``state_basis`` the state revision the
        requester based the run on, ``request_entry`` a run started by a request
        (an agent's), which always returns its state.
        ``secrets_for`` limits the secrets bind fills (:func:`~murineshiftwork.logic.
        bind.bind`): a check that uses part of the run, never the run itself.

        Raises:
            RunV3Error: the combination is not in the config, a hook is unknown,
                or the state cannot go where it is asked to.
            ConfigError: the config refuses the run (``StaleStateError``: the
                state in force is not the one the requester based it on).
            BindError: this host cannot run it.
        """
        from murineshiftwork.config.frozen import thaw
        from murineshiftwork.config.host import load_host_file

        from murineshiftwork.logic.bind import bind
        from murineshiftwork.logic.migrate.view import RunView, v2_task_settings

        self._check_bundle_run(
            {"setup": setup, "task": task, "mode": mode}, ("setup", "task", "mode")
        )
        combo = {"setup": setup, "subject": subject, "task": task, "mode": mode}
        why = self.bridge.skip_reason(combo)
        if why:
            # a subject the bundle does not hold: name the bundle's run
            self._check_bundle_run({"subject": subject or None}, ("subject",))
            raise RunV3Error(
                f"{setup}/{subject}/{task}: {why.replace('tree', 'config')}"
            )
        if not self.bridge.packages[task].found:
            logger.warning("%s: no package task.v3.yaml found; level 0 is empty", task)
        # only this run's package: another task's package does not stop it
        if self.bridge.packages[task].problems:
            raise RunV3Error(
                "task package: " + "; ".join(self.bridge.packages[task].problems)
            )
        host = load_host_file() if host is None else host
        request = task_settings_request(
            self.bridge,
            combo,
            task_settings,
            files=self.files,
            state_basis=state_basis,
        )
        check_set_types(self.bridge, task, request)
        resolution = self.bridge.resolution(
            combo, request=request, machine=host.machine
        )
        run = resolution.run
        # the subject as its key: -s may name its folder or an alias
        self._check_bundle_run(
            {"subject": run.subject.name if run.subject is not None else None},
            ("subject",),
        )
        refuse_unmapped(self.bridge.table, task, run)
        # subject state and valve calibrations alike
        state_write, state_from = state_write_target(
            has_tree=self.root is not None,
            policy=host.policy.state_write,
            cli=state_to,
            request=request_entry,
        )
        bound = bind(
            run,
            host,
            simulate=simulate,
            now=now,
            host_set=host_set,
            secrets_for=secrets_for,
        )
        pkg = self.bridge.packages[task]
        host_paths = _host_paths(bound, self.root)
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
            config_root=str(self.root) if state_write == "tree" else "",
            tree=str(self.root or ""),
            migrate=dict(self.migrate),
            state_dirty=self.state_dirty,
            overrides=resolution.overrides,
            state_write=state_write,
            state_write_from=state_from,
            state_source=resolution.state_source,
            document=self.bridge.document,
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
        the bound run gives this host's paths (the data dir). Only the secrets the
        cameras use are filled (the camera agents' token): a secret of another
        service that is not set on this host does not refuse the check.

        Raises:
            RunV3Error: the setup is not in the config.
            ConfigError: the config refuses the setup.
            BindError: this host cannot bind it (another machine's setup).
        """
        from murineshiftwork.config.frozen import thaw

        from murineshiftwork.logic.bind import SECRETS_OF_CAMERAS
        from murineshiftwork.logic.migrate.view import RunView, v2_camera_groups

        bound = self.bind_setup(
            setup, host=host, host_set=host_set, secrets_for=(SECRETS_OF_CAMERAS,)
        )
        run = bound.run
        view = RunView(
            task="",
            settings=bound.settings,
            requires=tuple(run.requires),
            uses=thaw(run.uses),
            devices=bound.devices,
            boxes=bound.boxes,
            host_paths=_host_paths(bound, self.root),
            package={},
            procedure=None,
        )
        return bound.with_camera_agents(v2_camera_groups(view, inline=True)), bound

    def bind_setup(
        self,
        setup: str,
        *,
        host: Any = None,
        host_set: Sequence[str] = (),
        simulate: bool = True,
        secrets_for: Collection[str] | None = None,
    ) -> Any:
        """The check run of ``setup`` (machine and setup levels only: no task, no
        subject) bound on this host: its devices, its box with the calibrations in
        force, ports and paths. ``simulate`` (default) binds without the device
        links; a command that opens a device binds with ``simulate=False``, so a
        missing link refuses it. ``secrets_for`` as for :func:`~murineshiftwork.
        logic.bind.bind`.

        Raises:
            RunV3Error: the setup is not in the config.
            ConfigError: the config refuses the setup.
            BindError: this host cannot bind it (another machine's setup).
        """
        from murineshiftwork.config import RunRequest
        from murineshiftwork.config.layered_resolve import resolve_layered

        from murineshiftwork.logic.bind import bind

        if setup not in self.bridge.document.setups:
            raise RunV3Error(f"no setup {setup!r} in the config")
        run = resolve_layered(
            self.bridge.loaded, RunRequest.check_run(setup), **check_run_kw(self.bridge)
        ).run
        return bind(
            run,
            host,
            simulate=simulate,
            host_set=host_set,
            secrets_for=secrets_for,
        )

    def _check_bundle_run(self, asked: dict[str, Any], keys: tuple[str, ...]) -> None:
        """Refuse a run of a bundle made for another run (one line)."""
        if self.bundle_run is None:
            return
        from murineshiftwork.logic.bundle import BundleError, check_run

        try:
            check_run(self.bundle_run, asked, keys)
        except BundleError as exc:
            raise RunV3Error(str(exc)) from None

    def _present(self, task: str, mode: str | None, run: Any) -> Any:
        """v2's rule for which keys a run's settings hold."""
        from murineshiftwork.logic.migrate.equivalence import present_rule

        return present_rule(self.bridge, task, mode, run)


def check_run_kw(bridge: Any) -> dict[str, Any]:
    """The resolve arguments of a setup's check run, as a run's: the tasks and
    procedures the installed packages bring are known, so a setup or machine file
    may write a block for a task the tree has no file of."""
    kw: dict[str, Any] = {
        "claims": bridge.claims,
        "known_tasks": bridge.session_tasks,
        "known_procedures": bridge.procedures,
    }
    if bridge.load_reference is not None:
        kw["load_reference"] = bridge.load_reference
    if getattr(bridge, "namespaces", None):
        kw["namespaces"] = bridge.namespaces
    if getattr(bridge, "translation", None) is not None:
        kw["translation"] = bridge.translation
    return kw


def _host_paths(bound: Any, root: Path | None) -> dict[str, str]:
    """The bound host paths, with ``config`` the run's tree when it has one (``-cd``
    wins over the host file's ``paths.config``)."""
    paths = {"config": "", **bound.paths}
    if root is not None:
        paths["config"] = str(root)
    return paths


def unmapped_settings(
    table: Any, task: str, run: Any, *, level: str | None = None
) -> list[str]:
    """The run's settings of ``task`` (``settings.tasks.<task>``, or its procedure's
    ``settings.procedures.<p>``) that the alias table cannot carry to the v2 task
    (for a procedure: to any task of the procedure).

    The task reads v2 keys only, so such a value would be recorded in ``run.json``
    as in force while the task never sees it (a typo, or a key the table does not
    know yet). Each line names the key, where it was set, and the nearest key the
    table does map. ``level`` limits it to the values set at that level (``run``:
    the ``-ts`` values).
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
    # hints name schema 3 paths, as the value was written: the task's own keys
    # (relative to its block) and core settings paths
    known = sorted(
        {
            r.removeprefix(scope + ".")
            for reach in reaches.values()
            for r in reach
            if r.startswith(scope + ".") or r.split(".", 1)[0] in CORE_SETTINGS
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
        if level is not None and _level(run.provenance, dotted) != level:
            continue
        rest = dotted.removeprefix(scope + ".")
        out.append(
            f"settings.{dotted} ({_where(run.provenance, dotted)}): "
            f"{task} has no such setting{_nearest(rest, known)}"
        )
    return out


def _level(provenance: Mapping[str, Any], dotted: str) -> str | None:
    source = provenance.get("/settings/" + dotted.replace(".", "/"))
    return None if source is None else source.level


def _where(provenance: Mapping[str, Any], dotted: str) -> str:
    source = provenance.get("/settings/" + dotted.replace(".", "/"))
    if source is None:
        return "?"
    origin = source.file or source.origin or source.level or "?"
    return f"{origin}:{source.line}" if source.line else str(origin)


def refuse_unmapped(
    table: Any, task: str, run: Any, *, level: str | None = None
) -> None:
    """Refuse the run's settings the task would not see (:func:`unmapped_settings`).

    Raises:
        RunV3Error: one line naming each, where it was set and the nearest key.
    """
    problems = unmapped_settings(table, task, run, level=level)
    if problems:
        raise RunV3Error(
            "settings refused (the task would not see them): " + "; ".join(problems)
        )


_refuse_unmapped = refuse_unmapped


CORE_SETTINGS: Final = ("barcode", "cameras", "sound", "hooks", "calibration_policy")
"""Settings keys core owns; a ``-ts`` key starting with one is a schema 3 path."""


def task_of_procedure(table: Any, name: str, installed: Collection[str]) -> str | None:
    """The installed package task that runs the procedure ``name`` (its name in
    the config, ``calibrate_liquid_static``), or None when ``name`` names no
    procedure. A procedure several installed tasks run is not chosen among."""
    tasks = [t for t in table.tasks() if table.procedure(t) == name and t in installed]
    return tasks[0] if len(tasks) == 1 else None


def split_task_settings(
    table: Any, task: str, items: Sequence[str]
) -> tuple[list[str], list[str]]:
    """``-ts`` strings as ``(v2 keys, schema 3 paths)``.

    A key the alias table names exactly for ``task`` is a v2 key, also under a core
    settings key (``barcode.bit_duration_ms``); else a key starting with a core
    settings key, ``tasks`` or ``procedures`` is a schema 3 path; a key the alias
    table names a parent of is a v2 key; any other key is the task's own schema 3
    key.
    """
    v2: list[str] = []
    schema3: list[str] = []
    for item in items:
        item = _without_settings_root(item)
        key = item.strip().strip("'\"").partition("=")[0].strip()
        first = key.split(".", 1)[0]
        if key and table.lookup(task, key) is not None:
            v2.append(item)
        elif first in (*CORE_SETTINGS, "tasks", "procedures"):
            schema3.append(item)
        elif table.lookup_prefix(task, key) is not None:
            v2.append(item)
        else:
            schema3.append(item)
    return v2, schema3


SETTINGS_ROOT: Final = "settings."
"""The payload root of every settings path; ``-ts`` takes a path with or without it."""


def _without_settings_root(item: str) -> str:
    """``-ts settings.barcode.bits=3`` as ``barcode.bits=3``: a path written from the
    payload root is the same settings path. A task's or procedure's path as the
    config writes it (``procedures.flush.settings.valves``) is its settings path
    (``procedures.flush.valves``)."""
    text = item.strip().strip("'\"")
    if "=" not in text:
        return item
    if text.startswith(SETTINGS_ROOT):
        text = text[len(SETTINGS_ROOT) :]
    key, eq, value = text.partition("=")
    parts = key.strip().split(".")
    if (
        len(parts) > 3
        and parts[0] in ("tasks", "procedures")
        and parts[2] == "settings"
    ):
        text = ".".join(parts[:2] + parts[3:]) + eq + value
    return text if text != item.strip().strip("'\"") else item


def task_settings_request(
    bridge: Any,
    combo: Mapping[str, Any],
    items: Sequence[str],
    *,
    files: Sequence[Any] = (),
    state_basis: str | None = None,
) -> Any:
    """The run's request with its ``-ts`` strings as run-level settings.

    v2 keys are converted through the alias table as the package's defaults are
    (:func:`run_overrides`); schema 3 paths are ``--set`` strings
    (``RunRequest.with_sets``: a key that is not a core settings key belongs to the
    run's task or procedure). Every string is recorded in ``request.sets``, in the
    order given.

    Raises:
        RunV3Error: a v2 key the table derives at bind, dropped, or overlapping
            another (:func:`run_overrides`); a core settings path that is no
            settings key (:func:`check_core_sets`), or a value the settings rules
            refuse, in one line.
        ConfigError: a malformed schema 3 string, or one naming a level.
    """
    from murineshiftwork.config.frozen import thaw
    from pydantic import ValidationError

    task = combo["task"]
    v2, schema3 = split_task_settings(bridge.table, task, items)
    overrides = run_overrides(bridge.table, task, v2)
    check_core_sets(bridge.table, task, schema3)
    try:
        request = bridge.request(combo, overrides=overrides, files=files)
        data = thaw(request.with_sets(schema3).model_dump())
    except ValidationError as exc:
        raise RunV3Error("-ts refused: " + _validation_line(exc)) from exc
    data["sets"] = [str(i) for i in items]
    if state_basis is not None:
        data["state_basis"] = state_basis
    return type(request).model_validate(data)


def _validation_line(exc: Any) -> str:
    """A settings ``ValidationError`` as one line: ``settings.<path>: <message>``."""
    out = []
    for e in exc.errors():
        path = ".".join(map(str, e["loc"][1:]))  # below the request's overrides
        msg = str(e["msg"]).removeprefix("Value error, ")
        out.append(f"settings.{path}: {msg}" if path else msg)
    return "; ".join(out)


def _set_key(item: str) -> str:
    return item.strip().strip("'\"").partition("=")[0].strip()


def _model_of(annotation: Any) -> Any:
    """The model class or ``dict`` value type an (optional) field annotation holds:
    ``("model", cls)``, ``("dict", value type)``, or ``("leaf", None)``."""
    import typing

    from pydantic import BaseModel

    args = typing.get_args(annotation)
    origin = typing.get_origin(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "model", annotation
    if origin is dict:
        return "dict", args[1] if len(args) == 2 else Any
    for arg in args:  # Optional[X] / X | None
        kind, inner = _model_of(arg)
        if kind != "leaf":
            return kind, inner
    return "leaf", None


def _settings_key_known(path: Sequence[str]) -> bool:
    """Whether ``path`` (below ``settings``) is a key of the settings model: a
    mapping of named entries (``sound.<cue>``) takes any name, a block that allows
    extra keys (a hook's) takes any key below it."""
    from typing import Any as _Any

    from murineshiftwork.config.settings import SettingsEnvelope

    kind, node = "model", SettingsEnvelope
    for part in path:
        if kind == "model":
            if node.model_config.get("extra") == "allow":
                return True
            field_info = node.model_fields.get(part)
            if field_info is None:
                return False
            kind, node = _model_of(field_info.annotation)
        elif kind == "dict":
            if node is _Any:
                return True
            kind, node = _model_of(node)
        else:
            return False  # a key below a value
    return True


def _settings_paths(kind: str = "model", node: Any = None, prefix: str = "") -> list:
    """Every dotted key of the core settings model (``sound.<cue>.amplitude``), for
    the nearest-key hint."""
    from murineshiftwork.config.settings import SettingsEnvelope

    if node is None:
        node = SettingsEnvelope
    out: list[str] = []
    if kind == "model":
        for name, info in node.model_fields.items():
            if not prefix and name not in CORE_SETTINGS:
                continue
            path = f"{prefix}{name}"
            out.append(path)
            sub_kind, sub = _model_of(info.annotation)
            if sub_kind != "leaf":
                out += _settings_paths(sub_kind, sub, path + ".")
    elif kind == "dict" and node is not Any:
        sub_kind, sub = _model_of(node)
        if sub_kind != "leaf":
            out += _settings_paths(sub_kind, sub, prefix + "<name>.")
    return out


def check_core_sets(table: Any, task: str, schema3: Sequence[str]) -> None:
    """Refuse a ``-ts`` path under a core settings key (``barcode``, ``cameras``,
    ``sound``, ...) that is not a key of the settings model, in one line with the
    nearest settings key or v2 key of ``task``.

    Raises:
        RunV3Error: ``-ts refused: barcode.x: not a settings key; nearest: ...``.
    """
    unknown = []
    for item in schema3:
        key = _set_key(item)
        parts = key.split(".")
        if parts[0] in CORE_SETTINGS and not _settings_key_known(parts):
            unknown.append(key)
    if not unknown:
        return
    known = sorted(
        {
            *_settings_paths(),
            *(k for k, a in table.entries(task).items() if a.status != "dropped"),
        }
    )
    raise RunV3Error(
        "-ts refused: "
        + "; ".join(f"{k}: not a settings key{_nearest(k, known)}" for k in unknown)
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
    try:
        # a run's value is set for this run, as a mode or preset sets it: an entry
        # carried from modes only (levels: modes) is carried from -ts too
        conv = convert_block(table, task, block, mode=True)
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise RunV3Error(
            f"-ts {', '.join(flat)}: the value cannot be converted ({exc})"
        ) from exc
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
        raise RunV3Error("-ts refused: " + "; ".join(problems))
    procedure = table.procedure(task)
    if procedure:
        return {"procedures": {procedure: conv.procedure}} if conv.procedure else {}
    return conv.settings


def _nearest(key: str, known: Sequence[str]) -> str:
    import difflib

    # a setting given without the block it sits in (reward.x for curriculum.reward.x)
    close = [k for k in known if k.endswith("." + key)][:1]
    close = close or difflib.get_close_matches(key, known, n=1, cutoff=0.6)
    return f"; nearest: {close[0]}" if close else "; no close match"


def _kind(value: Any) -> str | None:
    """The kind of a package default a ``-ts`` value must match; None: any."""
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, list):
        if value and all(_kind(v) == "a number" for v in value):
            return "a list of numbers"
        return "a list"
    if isinstance(value, dict):
        return "a mapping"
    return None


def _matches(kind: str, value: Any) -> bool:
    if kind == "true or false":
        return isinstance(value, bool)
    if kind == "a number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "a list of numbers":
        return isinstance(value, list) and all(_matches("a number", v) for v in value)
    if kind == "a list":
        return isinstance(value, list)
    return isinstance(value, dict)


def check_set_types(bridge: Any, task: str, request: Any) -> None:
    """Refuse a run-level setting (``-ts``) whose value is not of the kind of the
    task package's default at its path (a word where a number is expected), before
    the task sees it.

    Raises:
        RunV3Error: one line naming the path, the value and the kind expected.
    """
    from murineshiftwork.config.frozen import thaw

    from murineshiftwork.logic.migrate.tree import leaves

    pkg = bridge.packages[task]
    procedure = bridge.table.procedure(task)

    def level(block: Any) -> Any:
        return ({"procedures": {procedure: block}} if procedure else block) or {}

    # the default, else a mode (a preset): a setting only modes set (a flush's
    # valves) has its kind there
    levels = [("the task's default", level(pkg.settings))] + [
        (f"the task's mode {name!r} has", level(block))
        for name, block in sorted((getattr(pkg, "modes", None) or {}).items())
    ]

    def found(path: tuple[str, ...]) -> tuple[str, Any]:
        for label, node in levels:
            for part in path:
                node = node.get(part) if isinstance(node, Mapping) else None
            if node is not None:
                return label, node
        return "", None

    for path, value in leaves(thaw(request.overrides) or {}):
        label, node = found(path)
        kind = _kind(node)
        if kind is not None and not _matches(kind, value):
            seen = f"{label} is {node!r}" if "default" in label else f"{label} {node!r}"
            raise RunV3Error(
                f"-ts settings.{'.'.join(path)}={value!r}: {kind} expected ({seen})"
            )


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
        cameras=bound.with_camera_agents(v2_camera_groups(view, inline=True)),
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
        "schema_minor": run.config_schema_minor,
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
        "state_write": prepared.state_write,
        "state_write_from": prepared.state_write_from or None,
        "state_source": prepared.state_source,
        "overrides": len(prepared.overrides),
    }


def write_records(prepared: PreparedRun, session_dir: str, basename: str) -> dict:
    """Write ``run.json`` and ``bound.json``; return the session YAML's ``config``."""
    from murineshiftwork.output import FilesConnector
    from murineshiftwork.session_model import RunRecord

    connector = FilesConnector(session_dir, basename)
    connector.store_run(
        RunRecord(
            request=prepared.request,
            resolved=prepared.run,
            overrides=list(prepared.overrides),
            state_write=prepared.state_write,
            state_write_from=prepared.state_write_from or None,
            prechecks=prepared.prechecks.record() if prepared.prechecks else None,
        )
    )
    record = prepared.bound.to_record(bound_at=datetime.now(UTC))
    connector.store_bound(record)
    logging.info(
        "Schema 3 run records: %s", ", ".join(sorted(connector.files.values()))
    )
    return config_block(prepared, record.sha256())


def _origin(origin: Any) -> str:
    where = origin.file or origin.origin or origin.kind
    where = f"{where}:{origin.line}" if origin.line else str(where)
    return f"{origin.level} {where}" if origin.level else where


def summary_lines(prepared: PreparedRun) -> list[str]:
    """The run's start summary as text: what it runs, from where, where its state
    goes, and every essential override (value, origin, what it replaced)."""
    run = prepared.run
    what = run.task.name if run.task else f"procedure {run.procedure.name}"
    choice = run.mode or (run.procedure.preset if run.procedure else None)
    subject = f" subject {run.subject.name}" if run.subject else ""
    files = [f.path for f in prepared.request.files]
    config = f"tree {prepared.tree}" if prepared.tree else "no tree"
    lines = [
        f"run: setup {run.setup.name}{subject} {what}"
        + (f" mode {choice}" if choice else ""),
        f"config: {config}" + (f"; -f {', '.join(files)}" if files else ""),
        f"state: from {prepared.state_source or 'none'}; written to "
        f"{prepared.state_write or '-'} ({prepared.state_write_from or '-'})",
    ]
    ns = getattr(run, "namespace", None)
    if ns is not None:
        lines.append(
            f"namespace: {ns.name}@{ns.version} ({ns.ref!r}, {ns.source}, "
            f"sha256 {ns.sha256[:12]})"
        )
    if prepared.request.sets:
        lines.append(f"-ts: {' '.join(prepared.request.sets)}")
    if prepared.overrides:
        lines.append(f"essential overrides ({len(prepared.overrides)}):")
        lines += [f"  {o.describe()}" for o in prepared.overrides]
    return lines


def subject_of_run(config: V3Config, name: str, namespace: Any) -> Any:
    """The subject ``msw run -s`` names: its key, its folder name under the run's
    ``namespace`` or an alias (``config.SubjectMatch``); prints which subject a
    folder name or alias is.

    Raises:
        UnknownNameError: no subject answers to ``name`` (names the nearest), or
            two do.
        RunV3Error: a subject's identity does not build a folder name under the
            namespace (a field the namespace refuses), in one line naming it.
    """
    from murineshiftwork.config import ConfigError, find_subject

    subjects = config.bridge.document.subjects
    try:
        match = find_subject(subjects, name, namespace)
    except ConfigError:
        raise
    except ValueError as exc:
        raise RunV3Error(_bad_identity(subjects, namespace, exc)) from exc
    if match.kind != "key":
        print(f"{name} is subject {match.key} ({match.kind}); folder {match.folder}")
    return match


def subject_ids(config: V3Config, key: str, namespace: Any) -> dict[str, str]:
    """The subject's ids as ``namespace`` names them: the key under the
    namespace's key field, and each identity field its folder name is built from.
    Empty for a test subject."""
    if key.startswith("_"):
        return {}
    identity = config.bridge.document.subjects[key].identity
    return namespace.subject_ids(key, identity.fields())


def _bad_identity(subjects: Mapping[str, Any], namespace: Any, exc: Exception) -> str:
    """The refusal of a subject lookup that failed building a folder name: the
    subject whose identity the namespace refuses, and why."""
    from murineshiftwork.config.models import subject_dir_of

    for key, subject in subjects.items():
        try:
            subject_dir_of(key, subject.identity, namespace)
        except ValueError as found:
            return f"subject {key}: {found}; fix its identity"
    return f"subject lookup: {exc}"


def namespace_of_run(run: Any) -> Any:
    """The :class:`~murineshiftwork.namespace.Namespace` a resolved run carries:
    exactly the spec it was resolved with, whatever this host ships."""
    from murineshiftwork.config.frozen import thaw
    from murineshiftwork.namespace import Namespace

    ns = run.namespace
    return Namespace.from_content(thaw(ns.content), source=ns.source, name=ns.name)


def tree_namespace(config: V3Config, given: str = "") -> Any:
    """The namespace of a command that has no setup (subject commands,
    ``check-subjects``): ``given`` (``--namespace``: a built-in name or a spec file
    path), else the one namespace the tree's machines and setups name.

    Raises:
        RunV3Error: none is named; one line.
        SeveralNamespacesError: several are named; one line.
        ConfigError: the reference or spec cannot be used.
    """
    from murineshiftwork.config.layered_resolve import owner_namespace
    from murineshiftwork.config.resolve import read_reference_file
    from murineshiftwork.namespace import (
        NamespaceError,
        is_file_reference,
        load_namespace,
    )

    if given:
        path = Path(given).resolve()
        try:
            return load_namespace(
                given,
                read=(lambda _: read_reference_file(path, given))
                if is_file_reference(given)
                else None,
                recorded=str(path) if is_file_reference(given) else None,
            )
        except NamespaceError as exc:
            raise RunV3Error(f"--namespace: {exc}") from None
    loaded = config.bridge.loaded
    found: dict[str, list[str]] = {}
    spec: dict[str, Any] = {}
    for section in ("machines", "setups"):
        for name in getattr(config.bridge.document, section):
            choice = owner_namespace(
                loaded,
                section,
                name,
                load_reference=config.bridge.load_reference,
                builtins=getattr(config.bridge, "namespaces", None),
            )
            if choice is None:
                continue
            ns = choice.namespace
            found.setdefault(ns.sha256, []).append(f"{section}.{name}")
            spec[ns.sha256] = ns
    if not found:
        raise RunV3Error("no machine or setup names a namespace; pass --namespace")
    if len(found) > 1:
        names = "; ".join(
            f"{spec[sha].label}: {', '.join(owners)}" for sha, owners in found.items()
        )
        raise SeveralNamespacesError(
            f"the tree names several namespaces ({names}); pass --namespace"
        )
    return next(iter(spec.values()))


def print_run_summary(prepared: PreparedRun) -> None:
    """Log the start summary (INFO, so the console and the log both have it), then
    print a table of the essential overrides, each with the value in force, where
    it came from and what it replaced."""
    for line in summary_lines(prepared):
        logger.info("%s", line)
    print_overrides(prepared.overrides)


def print_overrides(overrides: Sequence[Any]) -> None:
    """Print the table of essential overrides (``Resolution.overrides``): each
    parameter with the value in force, where it came from and what it replaced."""
    from rich import get_console
    from rich.table import Table

    if not overrides:
        return
    console = get_console()
    table = Table(
        title=f"Essential parameters overridden ({len(overrides)})",
        title_justify="left",
        show_lines=False,
    )
    for column in ("parameter", "value", "from", "replaced"):
        table.add_column(column, overflow="fold")
    for o in overrides:
        table.add_row(
            o.pointer,
            repr(o.value),
            _origin(o.origin),
            "; ".join(f"{r.value!r} ({_origin(r)})" for r in o.replaced),
        )
    console.print(table)
