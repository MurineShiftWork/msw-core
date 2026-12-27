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
        if _is_refusal(args_dict, exc):
            logging.error("msw run refused: %s", exc)
            sys.exit(1)
        # Log, not re-raise: the root logger writes to the console and the central CLI log, so
        # the traceback lands in both once (an uncaught exception reaches the console only).
        logging.exception("msw %s failed", args_dict.get("command", ""))
        sys.exit(1)

    logging.debug("EXITING CLI.")
    if exit_code:
        sys.exit(exit_code)


def _check_v3_options(args_dict: dict) -> None:
    """``--v3`` names a tree, and the other ``--v3-*`` options need it."""
    from murineshiftwork.cli.evaluate import V3ArgsError

    tree = args_dict.get("config_v3")
    if tree is not None and not str(tree).strip():
        raise V3ArgsError("--v3 needs the schema 3 config tree (got an empty value)")
    if tree is None:
        given = [
            option
            for option, key in (
                ("--v3-migrate", "v3_migrate"),
                ("--v3-file", "v3_files"),
                ("--host-set", "host_set"),
            )
            if args_dict.get(key)
        ]
        if given:
            raise V3ArgsError(f"{', '.join(given)} without --v3: nothing was run")


def _refusals() -> tuple[type[BaseException], ...]:
    """Errors that refuse a ``--v3`` run with a message; no traceback is printed."""
    from murineshiftwork.config.errors import ConfigError

    from murineshiftwork.cli.evaluate import V3ArgsError
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.run_v3 import RunV3Error

    return (V3ArgsError, ConfigError, BindError, RunV3Error)


def _is_refusal(args_dict: dict, exc: BaseException) -> bool:
    """A refusal before anything ran: one line, no traceback.

    Besides the schema 3 refusals, a camera failing preflight under the ``raise``
    policy (any run): nothing has recorded yet, and the per-camera lines say why.
    """
    from murineshiftwork.cli.evaluate import V3ArgsError
    from murineshiftwork.hardware.camera.session import CameraStartError

    if isinstance(exc, V3ArgsError):
        return True
    if isinstance(exc, CameraStartError) and exc.phase == "preflight":
        return True
    v3 = args_dict.get("command") == "run" and args_dict.get("config_v3") is not None
    return v3 and isinstance(exc, _refusals())


def _dispatch(args_dict: dict) -> int:
    """Evaluate run arguments (``run`` only), then call the command."""
    # Only `run` needs the hardware/subject/task context built by evaluate_args.
    # All other commands - built-ins (init, setup, ...) and plugin subcommands
    # registered via the msw.cli entry-point group (e.g. `oe`) - dispatch
    # directly, so they must not be forced through run-task arg evaluation.
    if args_dict.get("command") == "run":
        _check_v3_options(args_dict)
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
