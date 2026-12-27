import contextlib
import datetime
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from murineshiftwork.hardware.camera.session import (
    reset_run_sessions,
    run_lost_cameras,
    run_recorded_cameras,
    run_requested_video,
)
from murineshiftwork.hardware.simulate_guard import mark_simulated
from murineshiftwork.logic.machine_config import (
    get_machine_config_path,
    resolve_config_dir,
    write_machine_config,
)
from murineshiftwork.logic.misc import print_box
from murineshiftwork.logic.run_context import RunContext
from murineshiftwork.logic.session_lock import (
    SetupLock,
    interrupt_running_acquisitions,
)
from murineshiftwork.logic.task_process import (
    mark_operator_stop,
    operator_stopped,
    reset_operator_stop,
)

#: ``msw run`` exit code: the task completed, but recorded no camera although it
#: asked for video (``camera_failure: continue`` let it go on, or every camera failed
#: after it started)
EXIT_DEGRADED = 3

#: ``msw run`` exit code: the task completed with video, but some requested camera
#: did not record, or failed while recording, while at least one did
EXIT_PARTIAL_CAMERAS = 4

#: ``msw run`` exit code: the operator ended the run (Ctrl-C), wherever it landed:
#: before the task started, during it or during the shutdown. It takes precedence
#: over 3 and 4; the camera record and the log keep the camera outcome.
EXIT_STOPPED = 130

# Device factory: (typed device config, resolved serial port) -> a DeviceProtocol wrapper. Keyed
# by the device *type* (SetupConfig device.type). Adding a device = a wrapper + one entry here.


def _make_bpod(cfg: Any, port: str) -> Any:
    from murineshiftwork.hardware.bpod.device import BpodDevice

    return BpodDevice(serial_port=port)


def _make_pulsepal(cfg: Any, port: str) -> Any:
    from murineshiftwork.hardware.pulsepal.device import PulsePalDevice

    return PulsePalDevice(serial_port=port)


def _make_stage(cfg: Any, port: str) -> Any:
    from murineshiftwork.cli.evaluate import _stage_device_to_controller_config
    from murineshiftwork.hardware.stage import StageDevice

    return StageDevice(
        serial_port=port, controller_config=_stage_device_to_controller_config(cfg)
    )


def _make_scale(cfg: Any, port: str) -> Any:
    from murineshiftwork.hardware.scale import ScaleDevice

    return ScaleDevice(
        serial_port=port,
        scale_type=getattr(cfg, "scale_type", "hx711"),
        baudrate=getattr(cfg, "baudrate", None),
        protocol=getattr(cfg, "scale_protocol", None),
    )


_DEVICE_REGISTRY: dict[str, Callable[[Any, str], Any]] = {
    "bpod": _make_bpod,
    "pulsepal": _make_pulsepal,
    "stage_tower": _make_stage,
    "scale": _make_scale,
}


def _make_sim_bpod(cfg: Any) -> Any:
    from murineshiftwork.hardware.bpod.device import BpodDevice

    return BpodDevice(serial_port="", simulate=True)


def _make_sim_scale(cfg: Any) -> Any:
    from murineshiftwork.hardware.scale import ScaleDevice

    return ScaleDevice(serial_port="", scale_type="sim")


def _make_sim_pulsepal(cfg: Any) -> Any:
    from murineshiftwork.hardware.pulsepal.device import PulsePalDevice

    return PulsePalDevice(serial_port="", simulate=True)


def _make_sim_stage(cfg: Any) -> Any:
    from murineshiftwork.hardware.stage import StageDevice

    return StageDevice(serial_port="", simulate=True)


# Simulation factories: a hardware-free stand-in per device type, so a task receives the same
# device collection under --simulate as it would on hardware (keyed by device type, as the real
# registry is).
_SIM_DEVICE_REGISTRY: dict[str, Callable[[Any], Any]] = {
    "bpod": _make_sim_bpod,
    "scale": _make_sim_scale,
    "pulsepal": _make_sim_pulsepal,
    "stage_tower": _make_sim_stage,
}


def _build_device_list(ctx: RunContext) -> list:
    """The DeviceProtocol wrappers to open for this run - the required devices from the setup.

    For each device in ``setup.devices`` whose name is in the task's ``required_devices`` (default
    ``["bpod"]``): resolve its serial port (RunContext by type, then by name, then the config's own
    ``device_port``) and build its wrapper from the registry. Devices with no registered factory or
    no resolvable port are skipped. Returns the (unopened) wrappers; HardwareManager opens them.
    """
    setup_config = ctx.setup
    if setup_config is None:
        return []
    required = set(ctx.task_settings.get("required_devices") or ["bpod"])
    device_list: list = []
    for dev_name, dev_cfg in setup_config.devices.items():
        if dev_name not in required:
            continue
        factory = _DEVICE_REGISTRY.get(dev_cfg.type)
        if factory is None:
            logging.warning(
                "No device factory for type %r (device %r): skipping",
                dev_cfg.type,
                dev_name,
            )
            continue
        port = ctx.ports.get(dev_cfg.type) or ctx.ports.get(dev_name)
        if not port:
            with contextlib.suppress(Exception):
                port = setup_config.device_port(dev_name)
        if port:
            device_list.append(factory(dev_cfg, port))
    return device_list


#: device names whose type differs from the name, for a required device the setup lacks
_SIM_TYPE_BY_NAME = {"stage": "stage_tower"}


def _build_sim_device_list(ctx: RunContext) -> list:
    """Simulation wrappers for the required devices, each a hardware-free stand-in.

    Mirrors :func:`_build_device_list` for ``--simulate``: the task receives the same device
    collection it would on hardware, but the devices are hardware-free (SimBpod, sim scale,
    :class:`SimPulsePal`, :class:`SimStage`). Every required device gets a stand-in, also when
    the setup lacks it (its type is then the device name, ``stage`` -> ``stage_tower``), so a
    task can be simulated on any setup. A required device type with no sim factory is omitted.
    """
    required = list(
        dict.fromkeys(ctx.task_settings.get("required_devices") or ["bpod"])
    )
    setup_devices = ctx.setup.devices if ctx.setup is not None else {}
    sims: list = []
    for dev_name in required:
        dev_cfg = setup_devices.get(dev_name)
        dev_type = (
            dev_cfg.type
            if dev_cfg is not None
            else _SIM_TYPE_BY_NAME.get(dev_name, dev_name)
        )
        factory = _SIM_DEVICE_REGISTRY.get(dev_type)
        if factory is None:
            logging.debug("simulate: no stand-in for device %r", dev_name)
            continue
        if dev_cfg is None and ctx.setup is not None:
            logging.info(
                "simulate: setup %r has no %r; using a simulated one",
                ctx.setup_name,
                dev_name,
            )
        sims.append(factory(dev_cfg))
    return sims


def _apply_stage_position(ctx: RunContext) -> None:
    """Move stage to the named position from task settings before task starts."""
    position_name = ctx.task_settings.get("stage_position")
    serial_port_stage = ctx.ports.stage
    if not position_name or not serial_port_stage:
        return
    if ctx.simulate:
        logging.info(f"simulate: not moving the stage to '{position_name}'")
        return

    calib_path = Path(ctx.task_settings.get("calibration_file_stage", "")).expanduser()
    if not calib_path.exists():
        logging.warning(
            f"stage_position '{position_name}' set but calibration file not found: {calib_path}"
        )
        return

    try:
        from one_axis_stage.controller import StageController
    except ImportError as _e:
        raise ImportError(
            "one-axis-stage is required for stage_position. "
            "Install with: pip install murineshiftwork[stage]"
        ) from _e

    with Path(calib_path).open(encoding="utf-8") as f:
        config = yaml.safe_load(f)
    config["connection"]["serial_port"] = serial_port_stage
    known = config.get("known_positions", {})
    if position_name not in known:
        logging.warning(
            f"stage_position '{position_name}' not in known_positions of {calib_path.name}"
        )
        return

    ctrl = StageController.from_config(config)
    target = known[position_name]
    for axis_name, axis_cfg in target.items():
        axis = ctrl.axes.get(axis_name)
        if axis is not None and hasattr(axis, "move_to"):
            axis.move_to(**axis_cfg)
    ctrl.disconnect()
    logging.info(f"Stage moved to position '{position_name}'")


def run_task(**args_dict):
    """
    msw run -s subject -t task
    msw run -s subject -t task -p serial_port

    Returns the run's exit code: 0, ``EXIT_DEGRADED``, ``EXIT_PARTIAL_CAMERAS`` or
    ``EXIT_STOPPED``.
    """
    from murineshiftwork.logic.log import suppress_third_party_console_handlers

    suppress_third_party_console_handlers()  # catch handlers added at import time

    # Resolved run context; fall back to building one if evaluate_args did not (e.g. a direct
    # call). Reads below come off the typed context; the task boundary still receives **args_dict.
    ctx = args_dict.get("run_context") or RunContext.from_args_dict(args_dict)

    # From here on every real device open refuses in a --simulate run (also in the task's
    # child process), so a task that builds its own connection cannot reach the rig.
    mark_simulated(ctx.simulate)
    reset_run_sessions()
    reset_operator_stop()
    stale_camera_groups = args_dict.pop("setup_camera_groups", None)
    try:
        with _setup_lock(ctx, stale_camera_groups):
            _run_task_locked(ctx, args_dict)
    except KeyboardInterrupt:
        # a Ctrl-C outside the task loop (camera warm-up, camera stop, teardown); the
        # session, if one started, was finalised as stopped on the way out
        mark_operator_stop()
    logging.debug("Task finished.")
    return _run_exit_code(ctx, args_dict)


def _setup_lock(ctx: RunContext, camera_groups: list | None):
    """The setup's session lock (``logic/session_lock.py``); none for a run without
    a setup.

    A dead previous owner's camera groups are reset and its running acquisitions
    marked ``interrupted`` before the lock is taken. A simulated run refuses a live
    owner like any run, but leaves a dead owner's lock in place: it resolves no
    camera groups, so it cannot do the camera reset of the recovery.
    """
    if not ctx.setup_name:
        return contextlib.nullcontext()
    if ctx.simulate:
        return SetupLock(ctx.setup_name, leave_stale=True)

    def _recover(old: dict) -> None:
        from murineshiftwork.hardware.camera.reset import reset_camera_groups

        reset_camera_groups(camera_groups or [])
        if old.get("session_container"):
            interrupt_running_acquisitions(old["session_container"])

    return SetupLock(ctx.setup_name, on_stale=_recover)


def _run_exit_code(ctx: RunContext, args_dict: dict) -> int:
    """``EXIT_STOPPED`` when the operator ended the run, whatever the cameras did;
    ``EXIT_DEGRADED`` when the run should have recorded video and no camera recorded;
    ``EXIT_PARTIAL_CAMERAS`` when some camera recorded and another requested one did
    not; else 0.

    Under ``camera_failure: raise`` a camera that fails at preflight or start ends the
    run there; one that fails after the start (while recording, or at the stop) is
    lost all the same, and the exit code says so under either policy.

    The run asked for video when the task setting ``record_video`` is on or a camera
    session of the task holds a ``with_video`` group: a task that records video by
    nature, or decides it from its own settings, has no ``record_video`` setting.
    """
    if operator_stopped():
        lost = run_lost_cameras()
        logging.warning(
            "Stopped by the operator; exit code %d%s",
            EXIT_STOPPED,
            f" (cameras that did not record: {', '.join(lost)})" if lost else "",
        )
        return EXIT_STOPPED
    if ctx.simulate:
        return 0
    if not (ctx.task_settings.get("record_video") or run_requested_video()):
        return 0
    if not args_dict.get("camera_groups"):
        return 0
    lost = run_lost_cameras()
    policy = ctx.camera_failure or "raise"
    if run_recorded_cameras():
        if not lost:
            return 0
        logging.warning(
            "Completed with partial camera loss (camera_failure=%s); "
            "cameras that did not record fully: %s; exit code %d",
            policy,
            ", ".join(lost),
            EXIT_PARTIAL_CAMERAS,
        )
        return EXIT_PARTIAL_CAMERAS
    logging.warning(
        "Completed degraded: the task asked for video but no camera recorded fully "
        "(camera_failure=%s); exit code %d",
        policy,
        EXIT_DEGRADED,
    )
    return EXIT_DEGRADED


def _run_task_locked(ctx: RunContext, args_dict: dict) -> None:
    import importlib

    _apply_stage_position(ctx)
    mod = importlib.import_module(f"murineshiftwork.tasks.{ctx.task_name}.task")

    # Which devices to open for this run. A caller that injected a bpod owns hardware itself;
    # otherwise build the collection - simulation stand-ins under --simulate, real devices when a
    # bpod port is set. The task receives the same `devices` collection either way.
    if args_dict.get("bpod"):
        device_list = []
    elif ctx.simulate:
        device_list = _build_sim_device_list(ctx)
    elif ctx.ports.bpod:
        device_list = (
            _build_device_list(ctx)
            if ctx.setup is not None
            else [_make_bpod(None, ctx.ports.bpod)]
        )
    else:
        device_list = []

    # The device collection is opened INSIDE TaskProcess (after the session folder exists, which
    # bpod needs for its pybpod workspace), so pass the unopened descriptors through and let
    # TaskProcess own the open/close lifecycle.
    args_dict["device_list"] = device_list
    # RunContext is the authoritative source for the resolved identity + ports it owns: overlay its
    # projection onto the boundary so the task receives ctx-resolved values (the rest of args_dict -
    # task_settings, config paths, runtime objects - flows unchanged). to_task_kwargs is now the LIVE
    # frozen boundary projection (pinned by test_run_task_boundary), the seam later phases use to
    # stop evaluate populating these keys.
    boundary_kwargs = {**args_dict, **ctx.to_task_kwargs()}
    # Cycle D Step 4: non-bpod device ports are resolved into the device collection (ctx.ports drives
    # construction), so they no longer cross the task boundary. bpod stays - TaskProcess opens it.
    for _dropped in ("serial_port_stage", "serial_port_scale", "serial_port_pulsepal"):
        boundary_kwargs.pop(_dropped, None)
    mod.run_task(**boundary_kwargs)


# ---------------------------------------------------------------------------
# murineshiftwork init


def run_init(**args_dict):
    """Write ~/.murineshiftwork/msw_machine.yaml with the given config_dir.

    Also creates the config_dir directory structure if it does not exist.
    """
    config_dir = Path(args_dict["config_dir"]).expanduser().resolve()

    # Create directory tree
    for sub in ("setups", "subjects", "tasks", "device_configs/cameras"):
        (config_dir / sub).mkdir(parents=True, exist_ok=True)

    extra = {}
    data_dir_arg = args_dict.get("data_dir", "")
    if data_dir_arg:
        data_dir = Path(data_dir_arg).expanduser().resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        extra["data_dir"] = str(data_dir)

    write_machine_config(config_dir, **extra)

    data_line = (
        f"Data dir:   {extra.get('data_dir', '(not set: defaults to ~/data)')}\n"
        if extra.get("data_dir")
        else ""
    )
    print_box(
        f"Initialised MSW on this machine.\n"
        f"Config dir: {config_dir}\n"
        f"{data_line}"
        f"Machine config: {get_machine_config_path()}\n\n"
        f"Next steps:\n"
        f"  murineshiftwork setup create <setup_name>\n"
        f"  murineshiftwork subject add -s <subject_name>"
    )


# ---------------------------------------------------------------------------
# murineshiftwork setup


def _write_yaml(path: Path, data: dict) -> None:
    """Write ``data`` to ``path`` as YAML with the project's standard dump options."""
    with path.open("w", encoding="utf-8") as f:
        yaml.dump(
            data, f, default_flow_style=False, allow_unicode=True, sort_keys=False
        )


def _rename_config(
    directory: Path, old_name: str, new_name: str, *, force: bool, label: str
) -> None:
    """Rename ``{old_name}.yaml`` → ``{new_name}.yaml`` in ``directory`` and update its ``name``.

    Shared by ``msw setup rename`` and ``msw subject rename``; ``label`` is the capitalised noun
    used in messages ("Setup"/"Subject").
    """
    if not new_name:
        print_box("--new-name is required for 'rename'.")
        return
    old_path = directory / f"{old_name}.yaml"
    new_path = directory / f"{new_name}.yaml"
    if not old_path.exists():
        print_box(f"{label} '{old_name}' not found at {old_path}.")
        return
    if new_path.exists() and not force:
        print_box(
            f"{label} '{new_name}' already exists at {new_path}. Use --force to overwrite."
        )
        return
    old_path.rename(new_path)
    with new_path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    raw["name"] = new_name
    _write_yaml(new_path, raw)
    print_box(f"Renamed {label.lower()} '{old_name}' -> '{new_name}'.")


def run_setup(**args_dict):
    """Create or show setup configs."""
    subcommand = args_dict["subcommand"]
    config_dir = Path(resolve_config_dir(args_dict.get("config_dir", "")))
    setups_dir = config_dir / "setups"

    if subcommand == "create":
        setup_name = args_dict["setup_name"]
        if not setup_name or not setup_name.strip():
            print(
                "Error: setup name is required. Usage: msw setup create <setup_name>",
                file=sys.stderr,
            )
            sys.exit(1)
        path = setups_dir / f"{setup_name}.yaml"
        if path.exists() and not args_dict.get("force", False):
            print_box(
                f"Setup '{setup_name}' already exists at {path}.\n"
                f"Use --force to overwrite."
            )
            return

        setups_dir.mkdir(parents=True, exist_ok=True)
        from murineshiftwork.logic.config.models import (
            BpodDevice as _BpodDevice,
        )
        from murineshiftwork.logic.config.models import (
            SetupConfig as _SetupConfig,
        )

        # Platform-aware port field: Windows uses a direct COM port; Linux uses
        # /dev/serial/by-path resolution (or a direct /dev/ttyACM0 via `port`).
        if sys.platform.startswith("win"):
            bpod_device = _BpodDevice(type="bpod", port="FILL_IN_COM_PORT")
            port_hint = "device 'port' values (e.g. COM3)"
        else:
            bpod_device = _BpodDevice(type="bpod", port_by_path="FILL_IN_PORT_BY_PATH")
            port_hint = (
                "device 'port_by_path' values (or set 'port' for a direct /dev/ttyACM0)"
            )
        skeleton = _SetupConfig(
            name=setup_name,
            devices={"bpod": bpod_device},
        ).model_dump()
        _write_yaml(path, skeleton)
        print_box(
            f"Created setup config skeleton: {path}\nEdit the file to fill in {port_hint}."
        )

    elif subcommand == "list":
        if not setups_dir.exists():
            print_box(f"No setups dir at {setups_dir}")
            return
        filt = args_dict.get("filter", "").lower()
        setups = sorted(p.stem for p in setups_dir.glob("*.yaml"))
        if filt:
            setups = [s for s in setups if filt in s.lower()]
        print_box(
            f"Available setups in {setups_dir}:\n"
            + "\n".join(f"  - {s}" for s in setups)
        )

    elif subcommand == "rename":
        setup_name = args_dict["setup_name"]
        if not setup_name:
            print(
                "Error: setup name is required. Usage: msw setup rename <name> --new-name <new>",
                file=sys.stderr,
            )
            sys.exit(1)
        _rename_config(
            setups_dir,
            setup_name,
            args_dict.get("new_name", ""),
            force=args_dict.get("force", False),
            label="Setup",
        )

    else:
        raise ValueError(f"Unknown setup subcommand: {subcommand!r}")


# ---------------------------------------------------------------------------
# murineshiftwork subject


def run_subject(**args_dict):
    """Add or list YAML-based subjects."""
    subcommand = args_dict["subcommand"]
    config_dir = Path(resolve_config_dir(args_dict.get("config_dir", "")))
    subjects_dir = config_dir / "subjects"
    subjects_dir.mkdir(parents=True, exist_ok=True)

    if subcommand == "add":
        subject_name = args_dict["subject"]
        if not subject_name or not subject_name.strip():
            print(
                "Error: subject name is required. Usage: msw subject add -s <name>",
                file=sys.stderr,
            )
            sys.exit(1)
        path = subjects_dir / f"{subject_name}.yaml"
        if path.exists() and not args_dict.get("force", False):
            print_box(f"Subject '{subject_name}' already exists at {path}.")
            return

        from murineshiftwork.logic.config.models import SubjectConfig

        cfg = SubjectConfig(
            name=subject_name,
            registered=datetime.datetime.now().isoformat(timespec="seconds"),
            project=args_dict.get("project", ""),
            experiment=args_dict.get("experiment", ""),
            comment=args_dict.get("comment", ""),
        )
        # task_state is machine-written progress, added lazily once a task actually runs;
        # a freshly registered subject shouldn't carry an empty placeholder for it.
        _write_yaml(path, cfg.model_dump(mode="json", exclude={"task_state"}))
        print_box(f"Registered subject '{subject_name}' at {path}")

    elif subcommand == "list":
        filt = args_dict.get("filter", "").lower()
        subjects = sorted(p.stem for p in subjects_dir.glob("*.yaml"))
        if filt:
            subjects = [s for s in subjects if filt in s.lower()]
        print_box(
            f"Registered subjects ({len(subjects)}) in {subjects_dir}:\n"
            + "\n".join(f"  - {s}" for s in subjects)
        )

    elif subcommand == "rename":
        _rename_config(
            subjects_dir,
            args_dict["subject"],
            args_dict.get("new_name", ""),
            force=args_dict.get("force", False),
            label="Subject",
        )

    elif subcommand == "remove":
        subject_name = args_dict["subject"]
        path = subjects_dir / f"{subject_name}.yaml"
        if path.exists():
            path.unlink()
            print_box(f"Removed subject '{subject_name}' (deleted {path}).")
        else:
            print_box(f"Subject '{subject_name}' not found at {path}.")

    else:
        raise ValueError(f"Unknown subject subcommand: {subcommand!r}")


# ---------------------------------------------------------------------------
# murineshiftwork action


def _parse_action_param(v: str):
    """Coerce a KEY=VALUE string value to int, float, or str."""
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    return v


def run_action(**args_dict):
    """msw action --setup <name> <device> <action> [key=value ...]

    Phase 1: opens a fresh Bpod connection, executes the action, disconnects.
    The connection is exclusive: do not run while a task session is active.
    """
    from murineshiftwork.hardware.bpod.actions import BpodActionDriver
    from murineshiftwork.hardware.bpod.factory import BpodFactory
    from murineshiftwork.logic.config.io import load_setup_config
    from murineshiftwork.logic.config.models import ActionRequest
    from murineshiftwork.logic.machine_config import resolve_config_dir

    setup_name = args_dict["setup"]
    device_key = args_dict["device"]
    action = args_dict["action"]
    params_raw = args_dict.get("params") or []

    params = {}
    for kv in params_raw:
        k, _, v = kv.partition("=")
        params[k.strip()] = _parse_action_param(v.strip())

    request = ActionRequest(
        setup=setup_name,
        device=device_key,
        action=action,
        params=params,
    )

    config_dir = resolve_config_dir(args_dict.get("config_dir", ""))
    setup_cfg = load_setup_config(config_dir, setup_name)
    if setup_cfg is None:
        raise ValueError(f"Setup '{setup_name}' not found in {config_dir}/setups/")

    device = setup_cfg.devices.get(device_key)
    if device is None:
        raise KeyError(
            f"Device '{device_key}' not in setup '{setup_name}'. "
            f"Available devices: {list(setup_cfg.devices)}"
        )

    serial_port = args_dict.get("serial_port_bpod", "/dev/ttyACM0")

    if device.type == "bpod":
        with BpodFactory(serial_port=serial_port) as bpod:
            bpod.open()
            driver = BpodActionDriver(bpod)
            driver.dispatch(request)
    else:
        raise ValueError(
            f"No action driver registered for device type '{device.type}'. "
            f"Supported: 'bpod'"
        )


# ---------------------------------------------------------------------------
# murineshiftwork calibration


def run_calibration(**args_dict):
    """Plot and save calibration charts as PDF."""
    from murineshiftwork.logic.calibration import save_calibration_pdfs
    from murineshiftwork.logic.log import setup_logging
    from murineshiftwork.logic.machine_config import resolve_config_dir

    setup_logging(level="INFO")

    config_dir = resolve_config_dir(args_dict.get("config_dir", ""))
    output_dir = args_dict.get("output_dir", ".")
    setup_name = args_dict.get("setup") or None

    saved = save_calibration_pdfs(
        config_dir=config_dir,
        setup_name=setup_name,
        output_dir=output_dir,
    )
    for path in saved:
        print(f"Saved: {path}")
    if not saved:
        print(
            "No calibration PDFs saved: check setup YAMLs contain bpod_valve calibration data."
        )
