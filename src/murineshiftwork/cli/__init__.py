import logging
import sys
from collections.abc import Sequence

from murineshiftwork.cli.evaluate import evaluate_args_v3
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

    if len(args) <= 1 and list(args[:1]) not in _RUN_ALONE:
        args = args + ["-h"]

    _refuse_removed_run_flags(args)
    args_dict = parse_args(args=args)
    try:
        exit_code = _dispatch(args_dict)
    except BpodConnectionError:
        sys.exit(1)
    except Exception as exc:
        verb = _expected_failure(args_dict, exc)
        if verb:
            command = args_dict.get("command", "")
            message = f"msw {command} {verb}: {_failure_message(exc)}"
            if _logging_set_up():
                logging.error(message)
            else:  # refused before the command set up its logging: no "ERROR:root:"
                print(message, file=sys.stderr)
            # the traceback still reaches the central log file (debug), not the console
            logging.debug("msw %s %s", command, verb, exc_info=exc)
            sys.exit(_refusal_exit(args_dict, exc))
        # Log, not re-raise: the root logger writes to the console and the central CLI log, so
        # the traceback lands in both once (an uncaught exception reaches the console only).
        logging.exception("msw %s failed", args_dict.get("command", ""))
        sys.exit(1)

    logging.debug("EXITING CLI.")
    if exit_code:
        sys.exit(exit_code)


#: commands that run with no argument (the others print their help)
_RUN_ALONE = (["init"], ["doctor"])  # a bare init asks what it needs


def _logging_set_up() -> bool:
    """Whether the root logger has a handler other than logging's own default one (which
    the first module-level logging call installs, printing ``LEVEL:root:``)."""
    return any(
        not (
            type(h) is logging.StreamHandler
            and h.formatter is not None
            and h.formatter._fmt == logging.BASIC_FORMAT
        )
        for h in logging.getLogger().handlers
    )


#: removed flags by command (``msw action`` dropped only the Bpod port)
_REMOVED_BY_COMMAND = {"run": None, "action": ("-b", "--port-bpod")}


def _removed_flag(word: str, flags: Sequence[str]) -> str:
    """The removed flag ``word`` gives, spaced (``-b COM9``), with ``=``
    (``--port-bpod=COM9``) or glued to its value (``-bCOM9``); ``""`` for none."""
    if not word.startswith("-"):
        return ""
    flag = word.split("=", 1)[0]
    if flag in flags:
        return flag
    if word.startswith("--"):
        return ""
    # a short flag glued to its value; the longest first (-ct before -c...)
    for short in sorted((f for f in flags if not f.startswith("--")), key=len)[::-1]:
        if word.startswith(short):
            return short
    return ""


def _refuse_removed_run_flags(args: list) -> None:
    """``msw run`` (and ``msw action``) with a flag the final command line dropped:
    one line naming what replaces it, exit 2 (as argparse for an unknown option),
    before the run's banner. ``--host TYPE:URL`` is refused the same way."""
    from murineshiftwork.cli.parser import REMOVED_RUN_FLAGS

    words = [str(a) for a in args]
    if not words or words[0] not in _REMOVED_BY_COMMAND:
        return
    command = words[0]
    flags = _REMOVED_BY_COMMAND[command] or tuple(REMOVED_RUN_FLAGS)
    for i, word in enumerate(words[1:], start=1):
        if word == "--":
            return
        flag = _removed_flag(word, flags)
        if flag:
            print(
                f"msw {command}: {flag} was removed; {REMOVED_RUN_FLAGS[flag]}",
                file=sys.stderr,
            )
            sys.exit(2)
        if command == "run" and word.split("=", 1)[0] == "--host":
            value = word.split("=", 1)[1] if "=" in word else ""
            if not value and i + 1 < len(words):
                value = words[i + 1]
            if ":" in value:
                kind = value.split(":", 1)[0].strip().lower() or "TYPE"
                print(
                    f"msw run: --host TYPE:URL was removed; give --host {kind} and "
                    f"services.{kind}.url in the host file (or --host-set "
                    f"services.{kind}.url=URL)",
                    file=sys.stderr,
                )
                sys.exit(2)


def _refusals() -> tuple[type[BaseException], ...]:
    """Errors that refuse a run with a message; no traceback is printed."""
    from murineshiftwork.config.errors import ConfigError

    from murineshiftwork.cli.evaluate import V3ArgsError
    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.run_v3 import RunV3Error

    return (V3ArgsError, ConfigError, BindError, RunV3Error, ConfigSourceError)


def _expected_failure(args_dict: dict, exc: BaseException) -> str | None:
    """``refused`` or ``aborted`` for an expected failure, printed as one line
    without a traceback; None for any other error.

    Refused, before anything ran: the config refusals of a run, a command pointed
    at a v2 tree or at a schema 3 tree it has no path for, a run a task refuses
    (``RunRefusedError``),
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
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.errors import RunRefusedError
    from murineshiftwork.logic.session_lock import SessionLockError
    from murineshiftwork.logic.task_settings import StickyTaskModeError

    if isinstance(exc, CameraStartError):
        return "refused" if exc.phase == "preflight" else "aborted"
    if _missing_package(exc):
        return "aborted"
    refused = (
        V3ArgsError,
        ConfigSourceError,
        Schema3TreeError,
        RunRefusedError,
        SessionLockError,
        StickyTaskModeError,
    )
    if isinstance(exc, refused):
        return "refused"
    # a run, and the config commands that load the config as a run does
    reads = args_dict.get("command") in (
        "run",
        "config",
        "tasks",
        "setup",
        "subject",
        "init",
    )
    return "refused" if reads and isinstance(exc, _refusals()) else None


#: commands whose help gives exit 2 for a config error (1 is a failed check)
_CHECKS: dict[str, frozenset[str] | None] = {
    "hardware": frozenset({"check"}),
    "cameras": frozenset({"check", "reset"}),
}


def _refusal_exit(args_dict: dict, exc: BaseException) -> int:
    """The exit code of an expected failure: 2 for a config the check commands
    cannot use (a v2 tree, none, one they cannot read), as for their own config
    errors; 1 otherwise."""
    from murineshiftwork.logic.config.io import Schema3TreeError
    from murineshiftwork.logic.config_source import ConfigSourceError

    if _named(_CHECKS, args_dict) and isinstance(
        exc, ConfigSourceError | Schema3TreeError
    ):
        return 2
    return 1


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


#: commands that read or write the v2 config layout only, by command and
#: subcommand (None: all): refused on a v2 tree (run msw config migrate) and on a
#: schema 3 tree (not available for schema 3 yet). The migrate tools (config
#: migrate, equivalence, diff, edits) read both layouts and are not listed.
#: Every command has a schema 3 path now.
_V2_ONLY: dict[str, frozenset[str] | None] = {}
#: commands that take the schema 3 config (``-cd``, the host file, ``-f``)
_SCHEMA3: dict[str, frozenset[str] | None] = {
    "run": None,
    "cameras": frozenset({"check", "reset"}),
    "action": None,
    "calibration": None,
    "config": frozenset({"validate", "show", "where", "bundle", "check-subjects"}),
    "tasks": frozenset({"list", "modes"}),
    "setup": None,
    "subject": None,
    "init": None,
    "doctor": None,
    "hardware": frozenset({"check"}),
}


def _named(table: dict[str, frozenset[str] | None], args_dict: dict) -> bool:
    command = args_dict.get("command")
    if command not in table:
        return False
    subs = table[command]
    # most commands name it subcommand; calibration names it action
    sub = args_dict.get("subcommand", args_dict.get("action"))
    return subs is None or sub in subs


#: commands that read a config only when one is given (installed packages else)
_TREE_OPTIONAL: dict[str, frozenset[str] | None] = {
    "tasks": frozenset({"list", "modes"}),
}


def _config_dir(args_dict: dict) -> str:
    """The config dir a command uses: ``-cd`` (``init``: the tree it names), else
    the host file's ``paths.config``. Only a command that needs a tree and is given
    neither, nor ``-f`` files, falls back to the v2 lookup (``MSW_CONFIG_DIR``, the
    v2 machine config), so a v2 rig is told to migrate; a tree the command does not
    use is never checked."""
    from murineshiftwork.logic.config_source import host_config_dir
    from murineshiftwork.logic.machine_config import resolve_config_dir

    given = str(args_dict.get("config_dir") or "")
    if given or args_dict.get("command") == "init":
        return given
    host = host_config_dir()
    if host or args_dict.get("files") or _named(_TREE_OPTIONAL, args_dict):
        return host
    return resolve_config_dir(cli_override="")


def _bundle_only(args_dict: dict) -> bool:
    """Whether the command's config is one bundle (``-f`` alone, no ``-cd``)."""
    from pathlib import Path

    from murineshiftwork.logic.config_source import _document_kind

    files = list(args_dict.get("files") or [])
    return (
        len(files) == 1
        and not args_dict.get("config_dir")
        and Path(files[0]).is_file()
        and _document_kind(Path(files[0])) == "bundle"
    )


def _check_config_tree(args_dict: dict) -> None:
    """Refuse, before anything is read or written: a v2 tree, for every command but
    the migrate tools; a schema 3 tree, or no tree, for a command without a schema 3
    path.

    Raises:
        V2TreeError: one line, ``v2 config tree: run msw config migrate``.
        Schema3TreeError: one line, ``not available for schema 3 yet``.
    """
    from murineshiftwork.logic.config.io import Schema3TreeError
    from murineshiftwork.logic.config_source import NOT_YET, V2TreeError, is_v2_tree

    schema3 = _named(_SCHEMA3, args_dict)
    v2_only = _named(_V2_ONLY, args_dict)
    if not schema3 and not v2_only:
        return
    if schema3 and _bundle_only(args_dict):
        return  # a bundle is the whole config: no tree is read
    config_dir = _config_dir(args_dict)
    if config_dir and is_v2_tree(config_dir):
        raise V2TreeError(config_dir)
    if schema3:
        return  # the command reads the schema 3 config (logic/config_source.py)
    sub = args_dict.get("subcommand")
    if args_dict.get("command") == "calibration":
        sub = args_dict.get("action")  # calibration names its subcommand action
    command = " ".join(str(p) for p in (args_dict.get("command"), sub) if p)
    raise Schema3TreeError(f"msw {command}: {NOT_YET}")


def _dispatch(args_dict: dict) -> int:
    """Evaluate run arguments (``run`` only), then call the command."""
    _check_config_tree(args_dict)
    # Only `run` needs the hardware/subject/task context built by evaluate_args.
    # All other commands - built-ins (init, setup, ...) and plugin subcommands
    # registered via the msw.cli entry-point group (e.g. `oe`) - dispatch
    # directly, so they must not be forced through run-task arg evaluation.
    if args_dict.get("command") == "run":
        _print_run_banner()
        args_dict = evaluate_args_v3(args_dict)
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
