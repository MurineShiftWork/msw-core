import logging
import sys

from murineshiftwork.cli.evaluate import evaluate_args
from murineshiftwork.cli.parser import parse_args
from murineshiftwork.hardware.bpod import BpodConnectionError, patch_user_settings
from murineshiftwork.logic.log import patch_logging_levels


def _print_run_banner():
    from murineshiftwork.logic.versions import msw_version_banner

    banner = msw_version_banner()
    print(banner)
    # log it too, so the exact software provenance lands in the session log
    logging.getLogger("murineshiftwork").info("msw packages:\n%s", banner)


def run_cli(*args):
    """Command line interface for Murine Shift Work."""
    patch_logging_levels()
    patch_user_settings()

    if not args:
        args = sys.argv[1:]

    if len(args) > 0 and not isinstance(args[0], str):
        args = args[0]

    if len(args) > 0 and str(args[0]).endswith(".py"):
        _, args = args[0], args[1:]

    if len(args) <= 1:
        args = args + ["-h"]

    args_dict = parse_args(args=args)
    try:
        exit_code = _dispatch(args_dict)
    except BpodConnectionError:
        sys.exit(1)
    except Exception as exc:
        verb = _expected_failure(args_dict, exc)
        if verb:
            command = args_dict.get("command", "")
            logging.error("msw %s %s: %s", command, verb, _failure_message(exc))
            # the traceback still reaches the central log file (debug), not the console
            logging.debug("msw %s %s", command, verb, exc_info=exc)
            sys.exit(1)
        # Log, not re-raise: the root logger writes to the console and the central CLI log, so
        # the traceback lands in both once (an uncaught exception reaches the console only).
        logging.exception("msw %s failed", args_dict.get("command", ""))
        sys.exit(1)

    logging.debug("EXITING CLI.")
    if exit_code:
        sys.exit(exit_code)


def _check_v3_options(args_dict: dict) -> None:
    """``--v3`` names a tree; ``--v3-file`` alone runs from the files, without a
    tree (``config_v3`` becomes ``""``); the other schema 3 options need one of them.
    """
    from murineshiftwork.cli.evaluate import V3ArgsError

    tree = args_dict.get("config_v3")
    if tree is not None and not str(tree).strip():
        raise V3ArgsError("--v3 needs the schema 3 config tree (got an empty value)")
    if tree is None and args_dict.get("v3_files"):
        args_dict["config_v3"] = ""  # a schema 3 run, from its files alone
        return
    if tree is None:
        given = [
            option
            for option, key in (
                ("--v3-migrate", "v3_migrate"),
                ("--host-set", "host_set"),
                ("--state-to", "state_to"),
            )
            if args_dict.get(key)
        ]
        if given:
            raise V3ArgsError(
                f"{', '.join(given)} without --v3 or --v3-file: nothing was run"
            )


def _refusals() -> tuple[type[BaseException], ...]:
    """Errors that refuse a ``--v3`` run with a message; no traceback is printed."""
    from murineshiftwork.config.errors import ConfigError

    from murineshiftwork.cli.evaluate import V3ArgsError
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.run_v3 import RunV3Error

    return (V3ArgsError, ConfigError, BindError, RunV3Error)


def _expected_failure(args_dict: dict, exc: BaseException) -> str | None:
    """``refused`` or ``aborted`` for an expected failure, printed as one line
    without a traceback; None for any other error.

    Refused, before anything ran: the schema 3 refusals of a ``--v3`` run, a v2
    command pointed at a schema 3 tree, a run a task refuses (``RunRefusedError``),
    a setup in use (``SessionLockError``), a subject config with a sticky task mode,
    and a camera failing preflight under the ``raise`` policy (any run).

    Aborted: a camera failing at start under the ``raise`` policy, and a package
    the run imports that is not installed (an optional one a task feature needs,
    such as a plotting library). The session may have started; ``TaskProcess``
    ended it (outcome, post-task hooks, manifest) before the error reached the CLI.
    """
    from murineshiftwork.cli.evaluate import V3ArgsError
    from murineshiftwork.hardware.camera.session import CameraStartError
    from murineshiftwork.logic.config.io import Schema3TreeError
    from murineshiftwork.logic.errors import RunRefusedError
    from murineshiftwork.logic.session_lock import SessionLockError
    from murineshiftwork.logic.task_settings import StickyTaskModeError

    if isinstance(exc, CameraStartError):
        return "refused" if exc.phase == "preflight" else "aborted"
    if _missing_package(exc):
        return "aborted"
    refused = (
        V3ArgsError,
        Schema3TreeError,
        RunRefusedError,
        SessionLockError,
        StickyTaskModeError,
    )
    if isinstance(exc, refused):
        return "refused"
    v3 = args_dict.get("command") == "run" and args_dict.get("config_v3") is not None
    return "refused" if v3 and isinstance(exc, _refusals()) else None


def _missing_package(exc: BaseException) -> str | None:
    """The top-level package a ``ModuleNotFoundError`` names, unless it is one of
    msw's own (a broken install is a bug, with its traceback)."""
    if not isinstance(exc, ModuleNotFoundError) or not exc.name:
        return None
    top = exc.name.split(".", 1)[0]
    return None if top == "murineshiftwork" else top


def _failure_message(exc: BaseException) -> str:
    """The one line an expected failure prints."""
    package = _missing_package(exc)
    if package:
        return (
            f"the package {package!r} is not installed in this environment "
            f"({exc}); install it, or the task package's extra that brings it, "
            "and run again"
        )
    return str(exc).strip()


#: v2 commands that write config files, by command and subcommand (None: all)
_V2_WRITERS: dict[str, frozenset[str] | None] = {
    "init": None,
    "setup": frozenset({"create", "rename"}),
    "subject": frozenset({"add", "rename", "remove"}),
    "config": frozenset({"upgrade", "migrate-subjects"}),
    "tasks": frozenset({"init-configs"}),
    "configs": frozenset({"archive"}),
}
#: v2 commands that read the v2 layout only (``run`` without ``--v3``)
_V2_READERS: dict[str, frozenset[str] | None] = {
    "run": None,
    "config": frozenset({"validate", "show"}),
    "doctor": None,
    "action": None,
    "calibration": frozenset({"plot"}),
}


def _named(table: dict[str, frozenset[str] | None], args_dict: dict) -> bool:
    command = args_dict.get("command")
    if command not in table:
        return False
    subs = table[command]
    # most commands name it subcommand; calibration names it action
    sub = args_dict.get("subcommand", args_dict.get("action"))
    return subs is None or sub in subs


def _check_v2_tree(args_dict: dict) -> None:
    """Refuse a v2 command on a schema 3 tree, before it reads or writes anything.

    Raises:
        Schema3TreeError: one line naming the tree.
    """
    from murineshiftwork.logic.config.io import refuse_v2_reader, refuse_v2_writer
    from murineshiftwork.logic.machine_config import resolve_config_dir

    if args_dict.get("command") == "run" and args_dict.get("config_v3") is not None:
        return
    writer = _named(_V2_WRITERS, args_dict)
    if not writer and not _named(_V2_READERS, args_dict):
        return
    if args_dict.get("command") == "init":
        config_dir = str(args_dict.get("config_dir") or "")
    else:
        config_dir = resolve_config_dir(cli_override=args_dict.get("config_dir") or "")
    if not config_dir:
        return
    if writer:
        refuse_v2_writer(config_dir)
    else:
        refuse_v2_reader(config_dir)


def _dispatch(args_dict: dict) -> int:
    """Evaluate run arguments (``run`` only), then call the command."""
    if args_dict.get("command") == "run":
        _check_v3_options(args_dict)
    _check_v2_tree(args_dict)
    # Only `run` needs the hardware/subject/task context built by evaluate_args.
    # All other commands - built-ins (init, setup, ...) and plugin subcommands
    # registered via the msw.cli entry-point group (e.g. `oe`) - dispatch
    # directly, so they must not be forced through run-task arg evaluation.
    if args_dict.get("command") == "run":
        _print_run_banner()
        if args_dict.get("config_v3") is not None:
            from murineshiftwork.cli.evaluate import evaluate_args_v3

            args_dict = evaluate_args_v3(args_dict)
        else:
            args_dict = evaluate_args(args_dict=args_dict)
        if "exit_flag" in args_dict:
            return 0

    # Call module. A Bpod connection failure raises BpodConnectionError (instead of the library
    # calling sys.exit); the operator already saw the boxed message, so run_cli translates it to
    # exit 1 at the CLI boundary. A GUI/RPC caller catches the exception instead.
    result = args_dict["func"](**args_dict)
    # `msw run` returns its exit code (3: completed degraded, 4: partial camera loss, see cli/execute.py)
    if args_dict.get("command") == "run" and isinstance(result, int):
        return result
    return 0


if __name__ == "__main__":
    run_cli()
