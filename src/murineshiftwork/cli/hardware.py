"""``msw hardware check``: a run's prechecks for a setup, without starting a run.

The config is read the way ``msw run`` reads it (``-cd`` or the host file's
``paths.config``, ``-f`` files, ``--host-set``). Without ``--task`` the setup is
bound as ``msw cameras check`` binds it (machine and setup levels only) and every
device and service of the setup is checked: every serial device is opened and
closed, every camera group configured and its agents asked for their status,
every service with an address reached, the data dir and the secrets checked.
With ``--task`` the run of that task (for ``--subject``) is prepared as ``msw run``
prepares it, and exactly what that run would check is checked: the devices the
task opens, its sound device, the cameras it starts.

The checks are :mod:`murineshiftwork.logic.prechecks`. A port this host has no
device node for fails its check instead of refusing the setup at bind.

Exit codes: 0 no required check failed, 1 a required check failed (or this host
cannot bind the setup), 2 a config error.
"""

from __future__ import annotations

import json
import sys
from typing import Any

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG_ERROR = 2


class HardwareCheckConfigError(Exception):
    """The setup or task cannot be checked: the config refuses it."""


def setup_plan(
    setup: str,
    task: str = "",
    subject: str = "",
    config: dict[str, Any] | None = None,
) -> Any:
    """The :class:`~murineshiftwork.logic.prechecks.PrecheckPlan` of a setup, or of
    a run of ``task`` on it; ``config`` holds ``config_dir``, ``files``,
    ``host_set`` and ``out_path`` as the command line gives them.

    Raises:
        BindError: this host cannot bind the setup.
        HardwareCheckConfigError: an unknown task.
        ConfigSourceError, RunV3Error, ConfigError: the config refuses it.
    """
    from murineshiftwork.cli.evaluate import (
        _resolve_camera_groups,
        _resolve_record_cameras,
    )
    from murineshiftwork.logic import prechecks as pc
    from murineshiftwork.logic.config.models import SetupConfig
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config, data_dir

    config = config or {}
    source = config_source(
        config.get("config_dir") or "",
        config.get("files") or [],
        need_aliases=bool(task),
    )
    v3 = V3Config.from_source(source)
    host_set = config.get("host_set") or []
    patched: dict[str, Any] = {}
    if task:
        from murineshiftwork.cli.tasks import find_task_by_name

        name = find_task_by_name(task_name=task)
        if not name:
            raise HardwareCheckConfigError(f"unknown task {task!r}")
        # bound as for a simulated run, so a missing device link is a failed
        # check here instead of a refusal at bind
        prepared = v3.prepare(
            setup, subject or "_test_subject", name, simulate=True, host_set=host_set
        )
        bound, setup_config = prepared.bound, prepared.setup
        patched = dict(prepared.settings)
    else:
        groups, bound = v3.setup_check(setup, host_set=host_set)
        failure = (bound.settings.get("cameras") or {}).get("failure")
        setup_config = SetupConfig(
            name=setup, cameras=groups, camera_failure=failure or "raise"
        )
    out_path, _ = data_dir(bound, config.get("out_path") or "")
    args: dict[str, Any] = {
        "config_dir": str(v3.root or ""),
        "config_file_camera": "",
        "out_path": out_path,
        "task": task,
        "settings.task.patched": patched,
        "settings.task.provenance": {},
    }
    _resolve_camera_groups(args, setup_config)
    if task:
        _resolve_record_cameras(args, patched)
    return pc.PrecheckPlan(
        bound=bound,
        opened=frozenset(patched.get("required_devices") or ["bpod"]) if task else None,
        camera_groups=list(args.get("camera_groups") or []),
        camera_policy=setup_config.camera_failure or "raise",
        sound_device=(
            pc.sound_device(patched, bound)
            if task
            else pc.setup_sound_device(bound)
            if pc.uses_sound(bound)
            else None
        ),
        attach=None,
        data_dir=out_path,
        simulate=False,
    )


def check_setup(
    setup: str,
    task: str = "",
    subject: str = "",
    config: dict[str, Any] | None = None,
) -> Any:
    """Run the prechecks of a setup (or of a run of ``task``); a host that cannot
    bind the setup gives one failed ``bind`` row per reason.

    Raises:
        HardwareCheckConfigError: the config refuses the setup or task (one line).
    """
    from murineshiftwork.config import ConfigError

    from murineshiftwork.logic import prechecks as pc
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.run_v3 import RunV3Error

    try:
        plan = setup_plan(setup, task, subject, config)
    except BindError as exc:
        return pc.bind_failure_report(exc.problems)
    except (ConfigSourceError, RunV3Error, ConfigError) as exc:
        raise HardwareCheckConfigError(str(exc).strip()) from exc
    return pc.run_prechecks(plan)


def hardware_check(
    setup: str,
    task: str = "",
    subject: str = "",
    config: dict[str, Any] | None = None,
    as_json: bool = False,
) -> int:
    """Check a setup, print the table (or JSON) and return the exit code."""
    from murineshiftwork.logic import prechecks as pc

    out: dict[str, Any] = {"setup": setup, "task": task or None}
    try:
        report = check_setup(setup, task, subject, config)
    except HardwareCheckConfigError as exc:
        message = str(exc).replace("\n", "; ")
        if as_json:
            print(json.dumps({**out, "ok": False, "error": message}, indent=2))
        else:
            print(f"msw hardware check: {message}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if as_json:
        out.update(ok=report.ok, prechecks=report.record())
        print(json.dumps(out, indent=2, default=str))
    else:
        what = f"setup {setup!r}" + (f", task {task!r}" if task else "")
        pc.print_table(report, title=f"Hardware check: {what}")
        print(pc.summary(report))
    return EXIT_OK if report.ok else EXIT_FAILED


def run_hardware_check(
    setup: str = "",
    setup_flag: str = "",
    task: str = "",
    subject: str = "",
    config_dir: str = "",
    files: list[str] | None = None,
    host_set: list[str] | None = None,
    out_path: str = "",
    as_json: bool = False,
    **_: Any,
) -> None:
    """Handler for ``msw hardware check``; the setup is positional or ``--setup``."""
    if setup and setup_flag and setup != setup_flag:
        print(
            f"msw hardware check: two setups given ({setup!r} and --setup "
            f"{setup_flag!r})",
            file=sys.stderr,
        )
        sys.exit(EXIT_CONFIG_ERROR)
    setup = setup or setup_flag
    if not setup:
        print(
            "msw hardware check: a setup is required: msw hardware check --setup "
            "<setup>",
            file=sys.stderr,
        )
        sys.exit(EXIT_CONFIG_ERROR)
    config = {
        "config_dir": config_dir,
        "files": files or [],
        "host_set": host_set or [],
        "out_path": out_path,
    }
    sys.exit(hardware_check(setup, task, subject, config, as_json))
