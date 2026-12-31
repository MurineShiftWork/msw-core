import contextlib
import json
import logging
import threading
import time
import uuid
from datetime import UTC
from pathlib import Path
from threading import Thread
from typing import Any

import yaml
from murineshiftwork.io import JsonlTrialDataWriter
from murineshiftwork.namespace import msw_file
from murineshiftwork.namespace.manifest import (
    append_acquisition_to_session,
    finalize_acquisition_in_session,
    init_acquisition_manifest,
    init_session_manifest,
)
from murineshiftwork.namespace.paths import generate_session_paths

from murineshiftwork.hardware.bpod import BpodConnectionError
from murineshiftwork.hooks import (
    HookContext,
    SessionAbortError,
    collect_hooks,
    run_post_hooks,
    run_pre_hooks,
)
from murineshiftwork.logic.host_info import (
    _get_git_commit,
    _get_host_info,
    _get_package_versions,
    _get_task_package,
    _resolve_msw_version,
)
from murineshiftwork.logic.interrupts import interrupts_raise, set_interrupt_handler
from murineshiftwork.logic.log import (
    add_session_log_handler,
    patch_logging_levels,
)
from murineshiftwork.logic.misc import (
    print_box,
)
from murineshiftwork.logic.paths import atomic_open_w, test_path_is_writable
from murineshiftwork.logic.reward_metadata import build_reward_metadata
from murineshiftwork.logic.session_lock import note_session_container


def _resolve_hook_setup(run_context, execution_config):
    """The resolved ``SetupConfig`` for hook collection.

    Prefers the typed ``RunContext`` (spine refactor); falls back to the legacy
    ``execution_config`` bundle when a caller has not threaded the context through. Both hold the
    same ``SetupConfig`` instance, so the two paths are equivalent. Returns ``None`` if neither is
    present.
    """
    if run_context is not None:
        return run_context.setup
    if execution_config is not None:
        return execution_config.setup
    return None


def _valve_calibrations_of(input_kwargs: dict) -> dict | None:
    """The setup's ``{port: ValveCalibration}`` for reward provenance, or None if no setup."""
    setup = _resolve_hook_setup(
        input_kwargs.get("run_context"), input_kwargs.get("execution_config")
    )
    return getattr(getattr(setup, "calibrations", None), "bpod_valve", None)


def _resolve_run_identifiers(input_kwargs: dict) -> tuple:
    """``(debug, session_type, acq_type, session_version)`` from the RunContext, else the kwargs.

    Prefers the typed ``run_context`` (spine refactor, Cycle B); falls back to the loose keys when
    a caller has not threaded the context through. Returns the raw values - the caller applies the
    same ``or None`` / ``or "msw"`` / ``or 1`` defaults as before. ``task_settings`` is deliberately
    NOT resolved here: it stays on the shared dict because pre-hooks mutate it for the task to see.
    """
    ctx = input_kwargs.get("run_context")
    if ctx is not None:
        return ctx.debug, ctx.session_type, ctx.acq_type, ctx.session_version
    return (
        input_kwargs.get("debug", False),
        input_kwargs.get("session_type"),
        input_kwargs.get("acq_type"),
        input_kwargs.get("session_version"),
    )


def _ctx_field(input_kwargs: dict, field: str, key: str, default: str = "") -> str:
    """A RunContext ``field`` if the context is threaded through, else ``input_kwargs[key]``.

    The single-field form of the Cycle B/C reads: prefer ``run_context.<field>``, fall back to the
    loose kwargs key. Used for the resolved string identifiers (setup name, session_type).
    """
    ctx = input_kwargs.get("run_context")
    if ctx is not None:
        return getattr(ctx, field)
    return input_kwargs.get(key, default)


def _strip_unserializable(obj):
    """Recursively make ``obj`` YAML-safe: drop callables, stringify ``Path``s, recurse
    through dicts/lists.

    ``Path`` is stringified rather than dropped like a callable: unlike a function object, a
    path is real, useful data (e.g. task_settings["session_paths"]["basepath"]) that
    ``yaml.safe_dump`` simply has no representer for - dropping it would silently lose
    information the same way an overly broad type filter upstream once did.
    """
    if isinstance(obj, dict):
        return {k: _strip_unserializable(v) for k, v in obj.items() if not callable(v)}
    if isinstance(obj, list):
        return [_strip_unserializable(v) for v in obj if not callable(v)]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _scoring_metric_of(task_settings: dict) -> str | None:
    """Flat ``scoring_metric`` (legacy tasks), else ``performance.scoring_metric``
    (the rebuilt sequence task)."""
    return task_settings.get("scoring_metric") or (
        task_settings.get("performance") or {}
    ).get("scoring_metric")


def _acquisition_metadata(cli_metadata: dict | None, framework: dict) -> dict:
    """The acquisition manifest's ``metadata`` block: ``--meta KEY=VALUE`` keys plus framework blocks.

    CLI keys are free-form. The framework blocks (``task``, ``reward``) are written by MSW and win
    on a name clash, with a warning, so ``--meta task=...`` cannot replace the task identity.
    """
    merged = dict(cli_metadata or {})
    for key in framework.keys() & merged.keys():
        logging.warning(
            "metadata key %r is reserved; ignoring --meta %s=%s", key, key, merged[key]
        )
    merged.update(framework)
    return merged


#: Extra Ctrl+C presses during a clean shutdown before it is abandoned.
FORCE_QUIT_PRESSES = 3


def _guard_shutdown_from_ctrl_c() -> None:
    """Make further Ctrl+C presses report progress instead of interrupting the clean shutdown.

    The ``FORCE_QUIT_PRESSES``-th extra press restores the default handler and interrupts, so a
    shutdown that hangs can still be abandoned. Only the main thread can set signal handlers.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    presses = 0

    def _on_ctrl_c(signum, frame):
        nonlocal presses
        presses += 1
        left = FORCE_QUIT_PRESSES - presses
        if left <= 0:
            interrupts_raise()
            raise KeyboardInterrupt
        logging.warning(
            "Still shutting down cleanly (saving data, closing hardware). "
            "Press Ctrl+C %d more time(s) to force quit and risk losing data.",
            left,
        )

    set_interrupt_handler(_on_ctrl_c)


_session_yaml_lock = threading.Lock()


def update_session_yaml(session_file_path, **sections):
    """Add or update top-level sections in .msw.session.yaml.

    Creates the file with msw_format_version: 2 if it does not exist yet.
    The rewrite is atomic (temp file + ``os.replace``): a crash mid-write leaves the previous
    file intact rather than a truncated YAML.
    Typical callers: task_objects writing task_settings or stage after init.
    """
    yaml_path = str(msw_file(session_file_path, "session.yaml"))
    p = Path(yaml_path)
    # the task thread and the operator's stop both update the file
    with _session_yaml_lock:
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        else:
            data = {"msw_format_version": 2}
        data.update(_strip_unserializable(sections))
        with atomic_open_w(yaml_path) as f:
            yaml.safe_dump(
                data,
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )


# A failing relay is logged on the first drop and then once every N drops, so a down monitor
# is visible in the session log without flooding it at trial rate.
RELAY_DROP_LOG_EVERY = 100
RELAY_STOP_TIMEOUT_S = 5.0


class TaskFailedError(RuntimeError):
    """The task thread ended with an exception; the session is marked aborted."""


class TaskRunner(Thread):
    """Base class for task threads.

    Subclass and override ``run()``.  Check ``self.continue_task`` in the run
    loop so ``stop()`` can interrupt gracefully.  No Qt dependency: GUI layers
    can wrap this in a QThread adapter if needed.
    """

    bpod: Any = None
    # Per-instance (set in __init__): a class-level dict would be shared by every runner.
    input_kwargs: dict[str, Any]
    continue_task = True

    def __init__(self, bpod=None, **kwargs):
        super().__init__(daemon=True)
        self.bpod = bpod
        self.input_kwargs = kwargs
        self.relay_drops = 0
        # The exception that ended run(), if any. A thread's exception never reaches the caller on
        # its own, so TaskProcess reads this to fail the session instead of reporting success.
        self.exception: BaseException | None = None
        self.prepare()

    def start(self) -> None:
        task_run = self.run

        def _run() -> None:
            try:
                task_run()
            except KeyboardInterrupt:
                logging.info("Task %s stopped by Ctrl+C", type(self).__name__)
            except BaseException as exc:
                self.exception = exc
                logging.exception("Task %s failed", type(self).__name__)

        self.run = _run  # type: ignore[method-assign]
        super().start()

    def prepare(self):
        """Override for setup work before the task starts (load settings, open video, etc.)."""
        logging.debug("No 'TaskRunner.prepare()' implementation.")

    def run(self) -> None:
        """Override with task loop logic.

        trial_index = 0
        max_trials = 1500
        while self.continue_task and trial_index < max_trials:
            ...
        """
        raise NotImplementedError(
            "This function has to get re-implemented in child classes."
        )

    def stop(self):
        self.continue_task = False

    def emit_trial(self, trial: dict, *, relay: dict | None = None) -> None:
        """Persist one scored trial through the framework, and optionally relay it.

        A migrated task calls this once per scored trial instead of writing the file and pushing to
        the monitor itself:
          - the durable write goes through the injected ``TrialDataWriter``
            (``input_kwargs['trial_writer']``), so the framework owns the destination path and the
            on-disk format;
          - if ``relay`` is given (the task's flat monitor event - a different, smaller shape than
            the stored ``trial``), it is dispatched to the trial relay queue best-effort (a down
            monitor never interrupts the task; dropped events are counted in ``relay_drops`` and
            logged on the first and every ``RELAY_DROP_LOG_EVERY``-th drop).

        A task that has not migrated never calls this, and the writer stays empty.
        """
        writer = self.input_kwargs.get("trial_writer")
        if writer is not None:
            writer.write_trial(trial)
        if relay is not None:
            relay_queue = self.input_kwargs.get("relay_queue")
            if relay_queue is not None:
                try:
                    relay_queue.put_nowait(relay)
                except Exception as exc:
                    self._note_relay_drop(exc)

    def _note_relay_drop(self, exc: Exception) -> None:
        """Count a relay event that could not be queued; warn on the first and every Nth drop.

        Never raises: a down or full monitor must not interrupt the task.
        """
        drops = getattr(self, "relay_drops", 0) + 1
        self.relay_drops = drops
        if drops == 1 or drops % RELAY_DROP_LOG_EVERY == 0:
            with contextlib.suppress(Exception):
                logging.warning(
                    "Monitor relay: dropped %d trial event(s) so far (%s: %s)",
                    drops,
                    type(exc).__name__,
                    exc,
                )

    def get_path(self, artifact: str) -> Path:
        """Return the session file path for *artifact* (e.g. 'df.jsonl', 'log')."""
        return msw_file(
            self.input_kwargs["session_paths"]["session_file_path"], artifact
        )


#: Set when the operator ended a session of this process (``stop_task`` or a Ctrl-C
#: reaching ``TaskProcess.__exit__``); the CLI reads it for the run's exit code.
_operator_stopped = False


def reset_operator_stop() -> None:
    """Forget an operator stop of an earlier run in this process."""
    global _operator_stopped
    _operator_stopped = False


def operator_stopped() -> bool:
    """Whether the operator ended a session of this run."""
    return _operator_stopped


def mark_operator_stop() -> None:
    """Record that the operator ended this run."""
    global _operator_stopped
    _operator_stopped = True


def hook_services(prepared: Any) -> dict:
    """The services a schema 3 run's hooks get: the bound machine's, except in a
    simulated run without ``--push`` (``PreparedRun.reach_services``), which hands
    them none, so no hook pushes the session anywhere."""
    if prepared is None:
        return {}
    if not getattr(prepared, "reach_services", True):
        logging.info("simulated run: hooks get no services (--push reaches them)")
        return {}
    return dict(prepared.bound.services)


class TaskProcess:
    """Manages one session: paths, bpod connection, task thread lifecycle.

    Bpod injection: pass a pre-opened ``RobustBpodSession`` via ``bpod=`` to let
    the caller (controller/hardware manager) own the hardware connection.  When
    ``bpod`` is None (default), TaskProcess opens the connection itself using
    ``serial_port_bpod``.
    """

    _stop_requested = False  # set by the first stop_task(); guards later Ctrl+C presses
    _session_ended = False  # set by _end_session(): the session's end ran once

    # Input
    serial_port = None
    task_in = None
    task_name = None
    subject = None
    # Mutable state is per-instance (set in __init__); class-level containers would be shared.
    input_kwargs: dict[str, Any]
    # Run task
    session_paths: Any = None
    bpod: Any = None
    bpod_baudrate = 115200
    serial_is_open = False
    task_runner = None
    # Hooks
    _pre_hooks: list
    _post_hooks: list
    _hook_ctx: Any = None
    # Trial relay (logic.trial_relay)
    _relay_queue: Any = None
    _relay_proc: Any = None
    # Framework-owned trial-data writer (inert unless a task emits)
    _trial_writer: Any = None
    # HardwareManager owning this run's device collection (None when a bpod/collection is injected)
    _hw_manager: Any = None
    session_uuid: str = ""
    # Misc
    exiting = False
    debug = False

    def __init__(
        self,
        serial_port_bpod=None,
        out_path=None,
        subject=None,
        task=None,
        bpod=None,
        devices: dict | None = None,
        auto_init=True,
        auto_start=True,
        linked_to=None,
        require_bpod=True,
        simulate=False,
        **kwargs,
    ):
        super().__init__()
        self._pre_hooks = []
        self._post_hooks = []
        self.serial_port = str(serial_port_bpod) if serial_port_bpod else ""
        self.out_path = str(out_path)
        self.subject = str(subject)
        self.task_in = str(task)
        self.input_kwargs = kwargs
        self.input_kwargs["subject"] = self.subject
        self.input_kwargs["serial_port_bpod"] = self.serial_port
        if devices:
            self.input_kwargs["devices"] = devices
        # Resolved run identifiers come from the typed RunContext (spine refactor, Cycle B),
        # falling back to the loose kwargs. task_settings is NOT among them (see helper docstring).
        _debug, _session_type, _acq_type, _session_version = _resolve_run_identifiers(
            self.input_kwargs
        )
        self.debug = _debug
        self.simulate = simulate
        # `simulate` is a named parameter here, so it is not in kwargs; tasks read it from
        # input_kwargs (it is part of the task boundary), so put it back.
        self.input_kwargs["simulate"] = bool(simulate)
        _v3_run = self.input_kwargs.get("v3_prepared")
        # a schema 3 run's id is its session's uuid
        self.session_uuid = (
            str(_v3_run.run.run_id) if _v3_run is not None else str(uuid.uuid4())
        )

        self.task_name = self.task_in
        _session_type = _session_type or None
        # v4.3: behaviour acquisitions are the "msw" acq system, with the task as
        # a visible token in the path (acq_type=msw, task=<name>). Typed
        # acquisitions (video_flir, pxi, ...) pass their own acq_type explicitly
        # and carry no task token.
        _acq_type = _acq_type or "msw"
        # task.yaml version is recorded in the session YAML (task_version), not as
        # a __vN path suffix -- v4.3 drops __vN on new writes.
        self.task_version = _session_version or 1
        self.session_paths = generate_session_paths(
            basepath=Path(self.out_path),
            subject=self.subject,
            task=self.task_name,
            acq_type=_acq_type,
            linked_to=linked_to,
            session_type=_session_type,
            acq_version=None,
            # schema 3: the namespace the run resolved with; else the built-in one
            namespace=self.input_kwargs.get("namespace"),
        )
        self.input_kwargs["task_name"] = self.task_name
        self.input_kwargs["session_paths"] = self.session_paths

        if not self.task_name and not self.debug:
            raise ValueError(
                f"Task to run '{self.task_in}' not found or not specific enough."
            )

        Path(self.session_paths["session_folder"]).mkdir(parents=True, exist_ok=False)
        target_file = Path(self.session_paths["session_folder"]) / ".write_test"
        if not test_path_is_writable(target_file) and not self.debug:
            raise PermissionError(f"Session files not writable at {str(target_file)}")

        _container = Path(self.session_paths["session_folder"]).parent
        init_session_manifest(_container, self.session_paths["host_session_name"])
        note_session_container(_container)
        append_acquisition_to_session(
            _container, self.session_paths["session_basename"]
        )
        # From here on the session exists: a failure ends it, never leaves it running.
        try:
            self._start_session(bpod, devices, require_bpod, auto_init, auto_start)
        except BaseException as exc:
            self._abort_start(exc)
            raise

    def _start_session(self, bpod, devices, require_bpod, auto_init, auto_start):
        """The constructor's work once the session folder and its manifest exist."""
        _container = Path(self.session_paths["session_folder"]).parent
        _host_info = self.input_kwargs.get("host_session_info")
        if _host_info is not None:
            from murineshiftwork.hardware.host_observer import observe_host

            observe_host(
                _container,
                _host_info,
                observer=self.session_paths["session_basename"],
                url=(self.input_kwargs.get("host_session_target") or {}).get("url", ""),
            )
        # Acquisition-level provenance so a loaded acquisition is self-describing:
        # the task schema version (which evaluator produced its trials) and the reward
        # config. Both follow the acquisition, so they live on the acquisition manifest.
        _ts = self.input_kwargs.get("settings.task.patched", {})
        acq_metadata: dict = {
            "task": {
                "task": self.task_name,
                "task_schema_version": self.task_version,
            }
        }
        _scoring_metric = _scoring_metric_of(_ts)
        if _scoring_metric:
            acq_metadata["task"]["scoring_metric"] = _scoring_metric
        reward_md = build_reward_metadata(
            _ts, _valve_calibrations_of(self.input_kwargs)
        )
        if reward_md:
            acq_metadata["reward"] = reward_md
        init_acquisition_manifest(
            self.session_paths["session_folder"],
            self.session_paths["session_basename"],
            metadata=_acquisition_metadata(
                self.input_kwargs.get("metadata"), acq_metadata
            ),
        )

        patch_logging_levels()
        add_session_log_handler(self.session_paths["session_file_path"])
        logging.info(
            "Session: task=%s subject=%s setup=%s",
            self.task_name,
            self.subject,
            _ctx_field(self.input_kwargs, "setup_name", "setup"),
        )
        _host = _get_host_info()
        logging.info(
            "Host: %s %s [%s] (%s) msw=%s commit=%s",
            _host.get("hostname", ""),
            _host.get("ip", ""),
            _host.get("mac", ""),
            _host.get("platform", ""),
            _resolve_msw_version(),
            _get_git_commit(),
        )
        logging.info("Session folder: %s", self.session_paths.get("session_folder", ""))
        # Framework-owned trial-data writer: a migrated task calls emit_trial() and the write lands
        # here instead of the task calling save_trial_data. Injected for every run but inert unless
        # the task emits -- exit_safely only finalises it when it has trials, so a task that still
        # writes its own file is untouched. Created after the session folder exists (its open()
        # would otherwise pre-create the folder and collide with the exclusive mkdir above).
        self._trial_writer = JsonlTrialDataWriter(
            msw_file(self.session_paths["session_file_path"], "df.jsonl")
        )
        self._trial_writer.open()
        self.input_kwargs["trial_writer"] = self._trial_writer
        _v3 = self.input_kwargs.get("v3_prepared")
        if _v3 is not None:
            from murineshiftwork.logic.run_v3 import write_records

            self._v3_config = write_records(
                _v3,
                self.session_paths["session_folder"],
                self.session_paths["session_basename"],
            )
            from murineshiftwork.logic.state_v3 import active_recorder

            # prepared (and active) with the run; from now on it records in the session
            self._v3_state = active_recorder()
            if self._v3_state is not None:
                self._v3_state.attach(
                    self.session_paths["session_folder"],
                    self.session_paths["session_basename"],
                )
        self.persist_settings()
        self._start_relay()

        # Build the hook context and load the hooks before the devices open: a run whose
        # devices fail still runs its post-task hooks (the end push) as it ends.
        _task_settings = self.input_kwargs.get("settings.task.patched", {})
        _execution_config = self.input_kwargs.get("execution_config")
        # Read the resolved setup from the typed RunContext (spine refactor), falling back to the
        # legacy execution_config bundle. The HookContext still receives execution_config for hooks
        # that read it (migrated in a later phase).
        _setup_config = _resolve_hook_setup(
            self.input_kwargs.get("run_context"), _execution_config
        )
        _v3 = self.input_kwargs.get("v3_prepared")
        self._hook_ctx = HookContext(
            subject=self.subject,
            task_name=self.task_name,
            task_settings=_task_settings,
            session_paths=self.session_paths,
            execution_config=_execution_config,
            services=hook_services(_v3),
            hooks_settings=(
                {h["path"]: h["settings"] for h in _v3.hooks.values()}
                if _v3 is not None
                else {}
            ),
            simulate=bool(getattr(self, "simulate", False)),
        )
        self._pre_hooks, self._post_hooks = collect_hooks(_setup_config, _task_settings)

        # Acquire the run's devices. A caller may inject a `bpod` handle or a pre-opened `devices`
        # collection and keep ownership; otherwise open the declared collection HERE - now that the
        # session folder exists, which bpod needs for its pybpod workspace. This is the single bpod
        # path (real, simulated, and the bare-serial-port fallback all go through the device wrapper
        # + HardwareManager); it replaces the old connect_bpod method.
        if bpod is None and devices is None:
            devices = self._open_devices(require_bpod)
        if bpod is None and devices is not None:
            bpod = devices.get("bpod")
        if devices is not None:
            self.input_kwargs["devices"] = devices

        if bpod is not None:
            logging.info(
                "Bpod: using %s handle",
                "device-collection" if self._hw_manager is not None else "injected",
            )
            self.bpod = bpod
            self.serial_is_open = True
        elif require_bpod:
            raise BpodConnectionError(
                "Bpod required but none available: no injected handle, no device list, "
                f"and no serial port (serial_port_bpod={self.serial_port!r})."
            )

        if auto_init:
            run_pre_hooks(
                self._pre_hooks,
                self._hook_ctx,
                provenance=self.input_kwargs.get("settings.task.provenance"),
            )
            logging.info("Task init: %s", self.task_name)
            self.init_task()
        if auto_start:
            logging.info("Task start: %s", self.task_name)
            self.run_task()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        # first, so a Ctrl+C during the teardown (camera stop, end push) warns
        # instead of cutting it short
        self._guard_teardown()
        task_exc = getattr(self.task_runner, "exception", None)
        status = self._end_status(exc_type, task_exc)
        failure = self._end_session(
            status,
            "completed" if exc_type is None and task_exc is None else "aborted",
        )
        if failure is not None:
            raise failure
        if exc_type is None and task_exc is not None:
            raise TaskFailedError(
                f"task {self.task_name!r} failed: {task_exc!r}"
            ) from task_exc

    def _guard_teardown(self) -> None:
        """Further interrupts warn while the session ends (installed once)."""
        if not self._stop_requested:
            _guard_shutdown_from_ctrl_c()

    def _abort_start(self, exc: BaseException) -> None:
        """End a session whose start failed: ``aborted`` (``stopped`` for an
        interrupt), with its outcome, post-task hooks and finalised manifest.

        The caller raises ``exc`` again; a failing step is only logged.
        """
        logging.error(
            "Session start failed (%s: %s); ending the session",
            type(exc).__name__,
            exc,
        )
        self._guard_teardown()
        if getattr(self, "_v3_state", None) is None and self.input_kwargs.get(
            "v3_prepared"
        ):
            # the start failed before the recorder was attached: it still ends here
            from murineshiftwork.logic.state_v3 import active_recorder

            self._v3_state = active_recorder()
        status = self._end_status(type(exc), None)
        failure = self._end_session(status, "aborted")
        if failure is not None:
            logging.error(
                "Ending the failed session also failed: %s: %s",
                type(failure).__name__,
                failure,
            )

    def _end_session(self, status: str, camera_reason: str) -> BaseException | None:
        """Every step that ends the session, each one run whatever the others did.

        The order matters: cameras stop and state is applied before the outcome,
        and the outcome is written before the post-task hooks, so a hook pushing the
        session folder carries all three. Each step that raises (an interrupt
        included) is logged and the next step runs. Returns the first exception;
        runs once, a second call returns None.
        """
        if self._session_ended:
            return None
        self._session_ended = True
        steps = [
            ("stop the cameras", lambda: self._stop_cameras(camera_reason)),
            ("apply the schema 3 state", self._finish_v3_state),
            ("record the outcome", lambda: self._record_outcome(status)),
            ("run the post-task hooks", self._run_post_hooks),
            ("record the hooks' output", self._record_hook_output),
            ("finalise the manifest", lambda: self._finalise_manifest(status)),
            ("end the host observation", self._end_host_observation),
            ("close the devices", self.exit_safely),
        ]
        first: BaseException | None = None
        for name, step in steps:
            try:
                step()
            except BaseException as exc:  # noqa: BLE001 - the next steps must still run
                logging.error(
                    "Session end: could not %s: %s: %s",
                    name,
                    type(exc).__name__,
                    exc,
                    exc_info=not isinstance(exc, SessionAbortError),
                )
                first = first or exc
        # the teardown guard is done: interrupts raise again
        if threading.current_thread() is threading.main_thread():
            interrupts_raise()
        return first

    @staticmethod
    def _stop_cameras(reason: str) -> None:
        from murineshiftwork.hardware.camera.session import stop_run_sessions

        stop_run_sessions(reason)

    def _run_post_hooks(self) -> None:
        if self._hook_ctx is not None:
            run_post_hooks(self._post_hooks, self._hook_ctx)

    def _finalise_manifest(self, status: str) -> None:
        if not self.session_paths:
            return
        finalize_acquisition_in_session(
            Path(self.session_paths["session_folder"]).parent,
            self.session_paths["session_basename"],
            status=status,
        )

    def _end_host_observation(self) -> None:
        _host_info = self.input_kwargs.get("host_session_info")
        if _host_info is None or not self.session_paths:
            return
        from murineshiftwork.hardware.host_observer import end_host_observation

        end_host_observation(
            Path(self.session_paths["session_folder"]).parent,
            _host_info,
            observer=self.session_paths["session_basename"],
            target=self.input_kwargs.get("host_session_target"),
        )

    def _record_hook_output(self) -> None:
        """The hooks' ``output`` in the session YAML (``hook_output``), after the
        post-task hooks: what they report, e.g. whether a push reached its server,
        stays with the session. Nothing when no hook wrote any."""
        output = getattr(self._hook_ctx, "output", None)
        if not output or not self.session_paths:
            return
        try:
            update_session_yaml(
                self.session_paths["session_file_path"], hook_output=dict(output)
            )
        except Exception:  # noqa: BLE001 - the record must not stop the teardown
            logging.exception("could not record the hooks' output")

    def _record_outcome(self, status: str) -> None:
        """The session YAML's ``outcome``: ``status`` (complete, stopped, aborted)
        with the exit code, result and cameras of :func:`run_outcome`. An aborted
        session exits 1, whatever its cameras did."""
        if not self.session_paths:
            return
        try:
            from murineshiftwork.logic.run_context import RunContext
            from murineshiftwork.logic.run_outcome import run_outcome

            kw = self.input_kwargs
            ctx = kw.get("run_context") or RunContext.from_args_dict(kw)
            outcome = run_outcome(
                ctx,
                kw.get("camera_groups"),
                stopped=status == "stopped" or operator_stopped(),
            )
            if status == "aborted":
                outcome.update(exit_code=1, result="aborted")
            update_session_yaml(
                self.session_paths["session_file_path"],
                outcome={"status": status, **outcome},
            )
        except Exception:  # noqa: BLE001 - the record must not stop the teardown
            logging.exception("could not record the run outcome")

    def _finish_v3_state(self) -> None:
        recorder = getattr(self, "_v3_state", None)
        if recorder is None:
            return
        try:
            record = recorder.finish()
        except Exception as exc:  # noqa: BLE001 - the records keep the updates
            logging.exception(
                "schema 3 state not applied; the updates stay in the session's "
                "state.jsonl"
            )
            # in the session YAML too, so the failure travels with the session
            record = recorder.failure_record(exc)
        if record and self.session_paths:
            update_session_yaml(
                self.session_paths["session_file_path"], state_apply=record
            )
        returned = getattr(recorder, "returned", None)
        if returned and self.session_paths:
            # state_write: return: the updated state travels with the session only
            update_session_yaml(
                self.session_paths["session_file_path"], state_return=returned
            )

    def _end_status(self, exc_type, task_exc) -> str:
        """The acquisition's session-manifest status at exit.

        ``aborted``: the task or the session raised. ``stopped``: the operator ended it
        (``stop_task``, which tasks call on Ctrl-C, or a Ctrl-C reaching here).
        ``complete``: the task ended by itself.
        """
        operator_end = exc_type is not None and issubclass(exc_type, KeyboardInterrupt)
        if task_exc is not None or (exc_type is not None and not operator_end):
            return "aborted"
        if operator_end:
            mark_operator_stop()
        if self._stop_requested or operator_end:
            return "stopped"
        return "complete"

    def _start_relay(self) -> None:
        from murineshiftwork.logic.trial_relay import relay_target

        # a schema 3 run: its bound logagent service; v2: the machine config
        target = relay_target(self.input_kwargs)
        if target is None:
            return
        log_url, bearer_token = target.url, target.token

        import multiprocessing
        from datetime import datetime

        from murineshiftwork.logic.trial_relay import TrialRelay

        self._relay_queue = multiprocessing.Queue(maxsize=500)
        setup = _ctx_field(self.input_kwargs, "setup_name", "setup")
        session_start_payload = {
            "subject": self.subject,
            "task": self.task_name,
            "setup": setup,
            "session_uuid": self.session_uuid,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "session_paths": {k: str(v) for k, v in (self.session_paths or {}).items()},
        }
        self._relay_proc = TrialRelay(
            self._relay_queue,
            log_url,
            setup=setup,
            session_start_payload=session_start_payload,
            session_uuid=self.session_uuid,
            bearer_token=bearer_token,
        )
        self._relay_proc.start()
        self.input_kwargs["relay_queue"] = self._relay_queue
        logging.debug("Trial relay started -> %s (setup=%r)", log_url, setup)

    def exit_safely(self):
        self.exiting = True
        # Finalise the trial-data write only if the task actually emitted (trial_count > 0). A task
        # that still writes its own file never touched the writer, so we leave its output alone.
        if self._trial_writer is not None:
            if self._trial_writer.trial_count > 0:
                with contextlib.suppress(Exception):
                    self._trial_writer.close()
            self._trial_writer = None
        if self._hw_manager is not None:
            # We opened the device collection: tear down every device (bpod included) in one place.
            self._hw_manager.close()
            self._hw_manager = None
            self.serial_is_open = False
        elif self.serial_is_open and self.bpod is not None:
            # Injected/legacy bpod handle we do not own a manager for.
            self.bpod.close_safely()
            self.serial_is_open = False
        self._stop_relay()

    def _stop_relay(self) -> None:
        """Stop the trial relay within ``RELAY_STOP_TIMEOUT_S``; leftover events are dropped.

        The relay is fire and forget (the trial data is on disk), so a backlog or a
        slow endpoint must not hold the run open: the relay gets the stop marker,
        then a bounded wait, then is terminated. The queue's feeder thread is not
        joined at exit, so events still buffered never block the interpreter.
        """
        queue, proc = self._relay_queue, self._relay_proc
        self._relay_queue = self._relay_proc = None
        if queue is None:
            return
        with contextlib.suppress(Exception):
            queue.put(None, timeout=1.0)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.join(timeout=RELAY_STOP_TIMEOUT_S)
                if proc.is_alive():
                    logging.warning(
                        "Monitor relay did not finish in %.0f s; queued trial events "
                        "are dropped (the trial data is on disk).",
                        RELAY_STOP_TIMEOUT_S,
                    )
                    proc.terminate()
                    proc.join(timeout=1.0)
        with contextlib.suppress(Exception):
            queue.cancel_join_thread()
            queue.close()

    def _open_devices(self, require_bpod: bool):
        """Open this run's declared devices, now that the session folder exists.

        Device descriptors come from ``input_kwargs['device_list']`` (built by the CLI from the
        setup + ports, or the sim stand-ins under ``--simulate``). As a fallback for a
        ``require_bpod`` run with no declared list, a lone bpod device is built from the serial port
        (or a ``SimBpod`` under simulate) - this is what replaced the old ``connect_bpod`` path.
        Returns the opened ``DeviceCollection``, or ``None`` when there is nothing to open.

        Bpod is opened WITHOUT a pybpod workspace (``workspace_path=None``), matching the pre-#63
        device-collection path. Setting the workspace makes pybpod keep a persistent Session, which -
        with a task that builds a new StateMachine every trial - segfaults during GC on real
        hardware (the ``connect_bpod`` path set it, but the collection path the rigs ran never did).
        """
        from murineshiftwork.hardware.bpod.device import BpodDevice
        from murineshiftwork.hardware.manager import HardwareManager

        device_list = list(self.input_kwargs.get("device_list") or [])
        if not device_list and (require_bpod or self.simulate):
            if self.simulate:
                device_list = [BpodDevice("", simulate=True)]
            elif self.serial_port:
                device_list = [BpodDevice(self.serial_port)]
        if not device_list:
            return None

        try:
            self._hw_manager = HardwareManager(device_list)
            return self._hw_manager.open()
        except (RuntimeError, ValueError, OSError) as exc:
            # RuntimeError: a connect that failed; ValueError: a preflight (the port is
            # not there); OSError: the serial layer refusing the port
            print_box(f"\n{exc}\n")
            # Typed error instead of sys.exit so a GUI/RPC caller is not killed; the CLI catches it
            # at the top level and exits 1 (see cli.run_cli).
            raise BpodConnectionError(str(exc)) from exc

    def persist_settings(self):
        data = {
            "msw_format_version": 2,
            "process": {
                "msw_version": _resolve_msw_version(),
                "git_commit": _get_git_commit(),
                "host": _get_host_info(),
                "session_uuid": self.session_uuid,
                "task": self.task_name,
                "subject": self.subject,
                # schema 3: the subject's key and the fields its folder name is
                # built from, named as the namespace in use names them
                **(
                    {"subject_ids": dict(self.input_kwargs["subject_ids"])}
                    if self.input_kwargs.get("subject_ids")
                    else {}
                ),
                "setup": _ctx_field(self.input_kwargs, "setup_name", "setup"),
                "serial_port": self.serial_port,
                "out_path": self.out_path,
                "session_folder": str(self.session_paths.get("session_folder", "")),
                "session_basename": self.session_paths.get("session_basename", ""),
                "datetime": self.session_paths.get("datetime", ""),
                # Namespace identity, written so the file is self-describing
                # without depending on its directory name surviving intact.
                "namespace_version": self.session_paths.get(
                    "namespace_spec_version", ""
                ),
                # which namespace built the paths: name, version, source, sha256
                "namespace": dict(self.session_paths.get("namespace") or {}),
                "acq_type": self.session_paths.get("acq_type", ""),
                "acq_version": self.session_paths.get("acq_version"),
                "task_version": self.task_version,
                # Exact software provenance: every installed MSW-stack distribution, and
                # which one provides the task that ran.
                "package_versions": _get_package_versions(),
                "task_package": _get_task_package(self.task_name),
                "session_type": _ctx_field(
                    self.input_kwargs, "session_type", "session_type"
                )
                or "",
                "host_session_name": self.session_paths.get("host_session_name", ""),
                # a simulated run used no real device; whoever reads the session
                # (a push, an analysis) can tell it from a real one
                "simulate": bool(getattr(self, "simulate", False)),
            },
        }
        # Every session records its resolved task settings; a task may overwrite the
        # section later (update_session_yaml) with its own view of them.
        data["task_settings"] = json.loads(
            json.dumps(
                _strip_unserializable(
                    self.input_kwargs.get("settings.task.patched") or {}
                ),
                default=str,
            )
        )
        ps_info = self.input_kwargs.get("host_session_info")
        if ps_info is not None:
            data["host_session"] = {
                "backend": ps_info.backend,
                "session_name": ps_info.session_name,
                "subject": ps_info.subject,
                "parent_directory": ps_info.parent_directory,
                **ps_info.extra,
            }
        if getattr(self, "_v3_config", None):
            data["config"] = self._v3_config
        yaml_path = str(
            msw_file(self.session_paths["session_file_path"], "session.yaml")
        )
        with atomic_open_w(yaml_path) as f:
            yaml.dump(
                data,
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )

    def init_task(self):
        """Import specific Task and make self.task_runner Thread."""
        import shutil

        from murineshiftwork.cli.tasks import load_task_module
        from murineshiftwork.logic.barcode import set_barcode_sink

        session_file_path = self.session_paths.get("session_file_path")
        if session_file_path:
            set_barcode_sink(
                lambda sent: update_session_yaml(session_file_path, barcodes=sent)
            )

        try:
            mod = load_task_module(self.task_name)
            task_class = mod.Task
        except (ImportError, AttributeError) as exc:
            raise ImportError(
                f"Cannot import 'Task' from task '{self.task_name}': {exc}"
            ) from exc

        plot_spec_src = Path(mod.__file__).parent / "plot_spec.yaml"
        if plot_spec_src.exists():
            dest = msw_file(self.session_paths["session_file_path"], "plot_spec.yaml")
            shutil.copy2(plot_spec_src, dest)
            logging.debug("plot_spec copied: %s", dest.name)

        self.task_runner = task_class(bpod=self.bpod, **self.input_kwargs)

    def run_task(self):
        """Run the Task thread."""
        self.task_runner.start()
        time.sleep(0.1)

    def is_running(self):
        return self.task_runner.is_alive()

    def stop_task(self):
        mark_operator_stop()
        if not self._stop_requested:
            self._stop_requested = True
            logging.warning(
                "Session end requested: finishing the current trial, saving data and closing "
                "hardware. Please wait, do not press Ctrl+C again."
            )
            _guard_shutdown_from_ctrl_c()
        if self.task_runner is not None and self.is_running():
            self._record_operator_stop()
            self.task_runner.stop()
            if self.bpod is not None:
                with contextlib.suppress(Exception):
                    self.bpod.stop_trial()
            logging.debug("Task stopped.")

    def _record_operator_stop(self) -> None:
        """Note in session.yaml when the operator stopped, and which Bpod trial ran.

        ``bpod_trial`` is the 1-based number of the Bpod trial running at the stop
        (barcode trials count), the one the stop aborts. With ``requested_at`` it
        accounts for the aborted trial's sync edges. The first stop only.
        """
        if getattr(self, "_operator_stop_recorded", False):
            return
        self._operator_stop_recorded = True
        path = (getattr(self, "session_paths", None) or {}).get("session_file_path")
        if not path:
            return
        from datetime import datetime

        record: dict = {"requested_at": datetime.now(UTC).isoformat()}
        with contextlib.suppress(Exception):
            record["bpod_trial"] = len(self.bpod.session.trials)
        try:
            update_session_yaml(path, operator_stop=record)
        except Exception:  # noqa: BLE001 - bookkeeping never blocks a stop
            logging.warning("operator stop not recorded in session.yaml", exc_info=True)
