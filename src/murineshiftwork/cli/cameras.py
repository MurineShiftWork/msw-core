"""``msw cameras check``: preflight the cameras of a setup without starting a run.

The command resolves the camera groups the way a run does, from the schema 3
config (the tree of ``-cd`` or the host file's ``paths.config``, and the ``-f``
files): every camera the setup uses or, with ``--task``, the groups a run of the
task starts (its ``record_video`` and ``record_cameras``), with the run's data dir
for RCE groups. Then it runs
``CameraSession.preflight``: backends are loaded, configured and asked for each
camera's state, and nothing records. The failure policy is not applied, so every
camera is reported. The backends are closed whatever happens, Ctrl+C included.

``--dry-run`` stops after resolving: it prints each group with its backend, units,
camera agents and their addresses, and the secrets bound for them (names and where
they come from, never values), and contacts nothing.

Only the secrets the cameras use are bound (the camera agents' token): a secret of
another service that is not set on this host does not fail the check.

Exit codes: 0 every camera ready (``--dry-run``: the config resolves), 1 a camera
missing or failed, 2 a config error.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

EXIT_READY = 0
EXIT_NOT_READY = 1
EXIT_CONFIG_ERROR = 2


class _ConfigError(Exception):
    """The setup, task or camera configuration cannot be checked."""


def _task_session(args: dict[str, Any], patched: dict[str, Any]):
    """The groups a run with these task settings starts.

    Without a ``record_video`` setting the task's code decides (video tasks pass
    ``record_video=True`` themselves), so every video group is checked; a
    preflight checking a camera the run leaves off is harmless, one missing a
    camera it starts is not. ``record_cameras`` still narrows them.
    """
    from murineshiftwork.cli.evaluate import _resolve_record_cameras
    from murineshiftwork.hardware.camera.session import CameraSession

    args["settings.task.patched"] = patched
    _resolve_record_cameras(args, patched)
    record_video = patched.get("record_video")
    session_video = True if record_video is None else bool(record_video)
    if record_video and not any(
        g.record == "with_video" for g in args["camera_groups"]
    ):
        raise _ConfigError("record_video is on but the setup has no video cameras")
    session = CameraSession.from_run(args, record_video=session_video)
    session.video_source = "task" if record_video is None else "settings"
    return session


def config_session(
    setup: str, task: str, config: dict[str, Any], subject: str = ""
) -> Any:
    """The ``CameraSession`` of a schema 3 config: every camera the setup uses, or,
    with ``task``, the groups a run of it for ``subject`` starts (by_task and
    subject settings included).

    ``config`` holds ``config_dir``, ``files``, ``host_set`` and ``out_path`` as
    the command line gives them.
    """
    return _resolve(setup, task, config, subject)[0]


def _resolve(
    setup: str, task: str, config: dict[str, Any], subject: str = ""
) -> tuple[Any, Any]:
    """The ``CameraSession`` of :func:`config_session` and the bound run it came
    from. Only the secrets the cameras use are bound."""
    from murineshiftwork.cli.evaluate import _resolve_camera_groups
    from murineshiftwork.hardware.camera.session import CameraSession
    from murineshiftwork.logic.bind import SECRETS_OF_CAMERAS
    from murineshiftwork.logic.config.models import SetupConfig
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    source = config_source(
        config.get("config_dir") or "",
        config.get("files") or [],
        need_aliases=bool(task),
    )
    v3 = V3Config.from_source(source)
    host_set = config.get("host_set") or []
    if not task:
        groups, bound = v3.setup_check(setup, host_set=host_set)
        args = _camera_args(v3, task, bound, config)
        _resolve_camera_groups(args, SetupConfig(name=setup, cameras=groups))
        return CameraSession(args["camera_groups"]), bound
    from murineshiftwork.cli.tasks import find_task_by_name

    name = find_task_by_name(task_name=task)
    if not name:
        raise _ConfigError(f"unknown task {task!r}")
    prepared = v3.prepare(
        setup,
        subject or "_test_subject",
        name,
        simulate=True,
        host_set=host_set,
        secrets_for=(SECRETS_OF_CAMERAS,),
    )
    args = _camera_args(v3, name, prepared.bound, config)
    _resolve_camera_groups(args, prepared.setup)
    return _task_session(args, dict(prepared.settings)), prepared.bound


def _camera_args(v3: Any, task: str, bound: Any, config: dict[str, Any]) -> dict:
    """The run arguments the camera code reads; the data dir as a run picks it."""
    from murineshiftwork.logic.run_v3 import data_dir

    out_path, origin = data_dir(bound, config.get("out_path") or "")
    if origin == "v2 default":
        logging.warning(
            "no paths.data in the host file and no -o: camera configs go to %s",
            out_path,
        )
    return {
        "config_dir": str(v3.root or ""),
        "config_file_camera": "",
        "out_path": out_path,
        "task": task,
    }


def _report(session) -> list[dict[str, Any]]:
    """Per group and camera: backend, version and the preflight state."""
    groups = []
    for g in session.record().groups:
        groups.append(
            {
                "name": g.name,
                "backend": g.backend,
                "backend_version": g.backend_version,
                "role": g.role,
                "record": g.record,
                "units": [
                    {
                        "name": u.name,
                        "hw_id": u.hw_id,
                        "ok": bool(u.ok),
                        "state": u.state,
                        "error_code": u.error_code,
                        "error": u.error,
                        "extra": u.extra,
                    }
                    for u in g.units
                ],
            }
        )
    return groups


def _print_table(groups: list[dict[str, Any]]) -> None:
    header = (
        "group",
        "backend",
        "version",
        "camera",
        "hw_id",
        "state",
        "code",
        "error",
    )
    rows = [
        (
            g["name"],
            g["backend"],
            g["backend_version"] or "-",
            u["name"],
            u["hw_id"] or "-",
            u["state"] or "-",
            u["error_code"] or "-",
            u["error"],
        )
        for g in groups
        for u in g["units"]
    ]
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(7)]
    for row in [header, *rows]:
        cells = [str(c).ljust(w) for c, w in zip(row[:7], widths, strict=True)]
        print("  ".join([*cells, str(row[7])]).rstrip())


def check_cameras(
    setup: str,
    task: str = "",
    as_json: bool = False,
    config: dict[str, Any] | None = None,
    subject: str = "",
    session_of: Any = None,
    dry_run: bool = False,
) -> int:
    """Preflight the cameras a run would start and print one line per camera.

    ``config`` (``config_dir``, ``files``, ``host_set``, ``out_path``) names the
    schema 3 config (:func:`config_session`); with ``task``, the groups a run of it
    for ``subject`` starts. ``session_of`` (no arguments) gives the camera session
    instead, for a caller that reads its config otherwise (``msw doctor``).
    ``dry_run`` prints what would be checked (:func:`plan_cameras`) and contacts
    nothing.

    Returns:
        ``EXIT_READY``, ``EXIT_NOT_READY`` or ``EXIT_CONFIG_ERROR``.
    """
    if dry_run:
        return plan_cameras(setup, task, as_json, config, subject)
    from msw_plugin_api.camera import CameraConfigError
    from murineshiftwork.config import ConfigError
    from pydantic import ValidationError

    from murineshiftwork.cli.preflight import camera_group_file_error
    from murineshiftwork.hardware.camera.selection import CameraSelectionError
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.run_v3 import RunV3Error

    out: dict[str, Any] = {"setup": setup, "task": task or None}
    session = None
    try:
        session = (
            session_of()
            if session_of is not None
            else config_session(setup, task, config or {}, subject)
        )
        errors = [e for e in map(camera_group_file_error, session.groups) if e]
        if errors:
            raise _ConfigError("\n".join(errors))
        session.preflight()
    except (
        _ConfigError,
        CameraConfigError,
        CameraSelectionError,
        ConfigSourceError,
        RunV3Error,
        ConfigError,
        BindError,
    ) as exc:
        return _config_error(out, str(exc), as_json)
    except ValidationError as exc:
        return _config_error(out, f"setup {setup!r}: {exc}", as_json)
    except Exception as exc:  # noqa: BLE001 - a backend refusing its settings
        return _config_error(out, f"{type(exc).__name__}: {exc}", as_json)
    finally:
        if session is not None:
            session.stop("camera check")

    groups = _report(session)
    units = [u for g in groups for u in g["units"]]
    ready = sum(u["ok"] for u in units)
    out.update(ok=ready == len(units), groups=groups)
    if task:
        # "task": no record_video setting; the task's code decides (all video groups checked)
        out["record_video_from"] = getattr(session, "video_source", "settings")
    if as_json:
        print(json.dumps(out, indent=2, default=str))
    elif not groups:
        print(f"no camera group starts for setup {setup!r}" + _for_task(task))
    else:
        _print_table(groups)
        if out.get("record_video_from") == "task":
            print(
                "record_video is not set in the config: the task decides, so "
                "every video group is checked"
            )
        print(
            f"{ready}/{len(units)} camera(s) ready in {len(groups)} group(s)"
            + _for_task(task)
        )
    return EXIT_READY if out["ok"] else EXIT_NOT_READY


def plan_cameras(
    setup: str,
    task: str = "",
    as_json: bool = False,
    config: dict[str, Any] | None = None,
    subject: str = "",
) -> int:
    """Resolve the cameras a check would preflight and print them, contacting none:
    per group its backend, record mode and config file, its units, the camera agents
    it names with their addresses on this host, and the secrets bound for them (name
    and source, never the value).

    Returns:
        ``EXIT_READY`` when the config resolves, else ``EXIT_CONFIG_ERROR``.
    """
    out: dict[str, Any] = {"setup": setup, "task": task or None, "dry_run": True}
    try:
        session, bound = _resolve(setup, task, config or {}, subject)
        errors = [e for e in map(_file_error, session.groups) if e]
        if errors:
            raise _ConfigError("\n".join(errors))
    except _config_errors() as exc:
        return _config_error(out, str(exc), as_json)
    except Exception as exc:  # noqa: BLE001 - as the check reports it
        return _config_error(out, f"{type(exc).__name__}: {exc}", as_json)
    groups = [_planned_group(g) for g in session.groups]
    out.update(
        ok=True,
        groups=groups,
        secrets=dict(getattr(bound, "secrets", {}) or {}),
    )
    if as_json:
        print(json.dumps(out, indent=2, default=str))
        return EXIT_READY
    if not groups:
        print(f"no camera group starts for setup {setup!r}" + _for_task(task))
        return EXIT_READY
    rows = [
        (g["name"], g["backend"], g["record"], kind, name, where)
        for g in groups
        for kind, name, where in (
            [("unit", u["name"], u["hw_id"] or "-") for u in g["units"]]
            + [("agent", a, url) for a, url in g["agents"].items()]
            or [("-", "-", "-")]
        )
    ]
    header = ("group", "backend", "record", "kind", "name", "hw_id / address")
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(5)]
    for row in [header, *rows]:
        cells = [str(c).ljust(w) for c, w in zip(row[:5], widths, strict=True)]
        print("  ".join([*cells, str(row[5])]).rstrip())
    for g in groups:
        if g["config"]:
            print(f"group {g['name']}: config {g['config']}")
    if out["secrets"]:
        names = ", ".join(f"{k} ({v})" for k, v in sorted(out["secrets"].items()))
        print(f"secrets bound for the cameras: {names}")
    elif any(g["agents"] for g in groups):
        print("no camera agent token in the host file (services.camera_agents.token)")
    print(
        f"dry run: {len(groups)} group(s) would be checked"
        + _for_task(task)
        + "; nothing contacted"
    )
    return EXIT_READY


def _planned_group(group: Any) -> dict[str, Any]:
    """One group of a dry run; the token is left out (its secret is listed)."""
    settings = dict(group.settings or {})
    agents = settings.get("agents") or {}
    config = settings.get("config")
    return {
        "name": group.name,
        "backend": group.backend,
        "record": group.record,
        "config": config
        if isinstance(config, str)
        else str((config or {}).get("file") or ""),
        "units": [
            {"name": u.name, "hw_id": getattr(u, "hw_id", "") or ""}
            for u in group.units
        ],
        "agents": {
            str(name): str((entry or {}).get("url") or "")
            for name, entry in agents.items()
        },
    }


def _file_error(group: Any) -> str:
    from murineshiftwork.cli.preflight import camera_group_file_error

    return camera_group_file_error(group)


def _config_errors() -> tuple[type[BaseException], ...]:
    """What a camera command reports as a config error (exit 2)."""
    from msw_plugin_api.camera import CameraConfigError
    from murineshiftwork.config import ConfigError
    from pydantic import ValidationError

    from murineshiftwork.hardware.camera.selection import CameraSelectionError
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.run_v3 import RunV3Error

    return (
        _ConfigError,
        CameraConfigError,
        CameraSelectionError,
        ConfigSourceError,
        RunV3Error,
        ConfigError,
        BindError,
        ValidationError,
    )


def _for_task(task: str) -> str:
    return f" for task {task!r}" if task else ""


def _config_error(out: dict[str, Any], message: str, as_json: bool) -> int:
    if as_json:
        out.update(ok=False, error=message, groups=[])
        print(json.dumps(out, indent=2))
    else:
        print(f"camera config error: {message}", file=sys.stderr)
    return EXIT_CONFIG_ERROR


def run_cameras_check(
    setup: str = "",
    task: str = "",
    config_dir: str = "",
    as_json: bool = False,
    setup_flag: str = "",
    subject: str = "",
    files: list[str] | None = None,
    host_set: list[str] | None = None,
    out_path: str = "",
    dry_run: bool = False,
    **_,
) -> None:
    """Handler for ``msw cameras check``; the setup is positional or ``--setup``."""
    if setup and setup_flag and setup != setup_flag:
        print(
            f"cameras check: two setups given ({setup!r} and --setup {setup_flag!r})",
            file=sys.stderr,
        )
        sys.exit(EXIT_CONFIG_ERROR)
    setup = setup or setup_flag
    if not setup:
        print(
            "cameras check: a setup is required: msw cameras check --setup <setup>",
            file=sys.stderr,
        )
        sys.exit(EXIT_CONFIG_ERROR)
    config = {
        "config_dir": config_dir,
        "files": files or [],
        "host_set": host_set or [],
        "out_path": out_path,
    }
    sys.exit(
        check_cameras(
            setup,
            task=task,
            as_json=as_json,
            config=config,
            subject=subject,
            dry_run=dry_run,
        )
    )
