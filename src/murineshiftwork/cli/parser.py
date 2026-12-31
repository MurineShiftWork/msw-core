import sys
from argparse import (
    SUPPRESS,
    Action,
    ArgumentDefaultsHelpFormatter,
    ArgumentParser,
    RawDescriptionHelpFormatter,
)
from textwrap import dedent

from murineshiftwork.cli.action import run_action
from murineshiftwork.cli.calibration import run_calibration
from murineshiftwork.cli.cameras import run_cameras_check
from murineshiftwork.cli.cameras_reset import run_cameras_reset
from murineshiftwork.cli.config_migrate import (
    run_config_diff,
    run_config_edits,
    run_config_equivalence,
    run_config_migrate,
)
from murineshiftwork.cli.config_subjects import run_config_check_subjects
from murineshiftwork.cli.config_v3 import (
    run_config_bundle,
    run_config_show,
    run_config_validate,
    run_config_where,
)
from murineshiftwork.cli.defaults import (
    available_tasks,
)
from murineshiftwork.cli.doctor import run_doctor
from murineshiftwork.cli.entities import run_setup, run_subject
from murineshiftwork.cli.execute import (
    run_task,
)
from murineshiftwork.cli.hardware import run_hardware_check
from murineshiftwork.cli.init_host import run_init
from murineshiftwork.cli.post import run_post_clean
from murineshiftwork.cli.tasks import (
    run_tasks_defaults,
    run_tasks_list,
    run_tasks_modes,
)
from murineshiftwork.logic.versions import msw_version_banner

# The version/copyright banner now appears ONCE, in the main `msw --help` header (below).
# Keep the subparser epilog empty so it is not repeated at the foot of every help page.
_CREDIT_EPILOG = ""


class ArgparseFormatter(ArgumentDefaultsHelpFormatter, RawDescriptionHelpFormatter):
    pass


def _add_session_args(parser):
    g = parser.add_argument_group("Session")
    g.add_argument(
        "-s",
        "--subject",
        type=str,
        default="_test_subject",
        help="Subject: its key in the config (subjects.<subject_id>), its folder "
        "name (built from the key and the identity fields by the namespace) or one "
        "of its identity.aliases. The session is written under the folder name",
    )
    g.add_argument(
        "-t",
        "--task",
        type=str,
        default="",
        help="Task name or unique substring of an installed task's name",
    )
    g.add_argument(
        "--setup",
        type=str,
        default="",
        help="Setup name, as defined in the config (setups.<name>); its machine must "
        "be this host's (the host file's machine)",
    )
    g.add_argument(
        "-o",
        "--out-path",
        type=str,
        default="",
        dest="out_path",
        help="Data dir for this run (default: the host file's paths.data)",
    )
    g.add_argument(
        "--link-to",
        dest="linked_to",
        type=str,
        default="",
        help=(
            "Host acquisition basename; nests this session inside an existing "
            "acquisition folder (skips subject dir)"
        ),
    )
    g.add_argument(
        "--session-type",
        dest="session_type",
        type=str,
        default="",
        help=(
            "Optional label for the session container "
            "(subject__datetime__SESSION_TYPE). Omitted by default, giving a "
            "bare subject__datetime container."
        ),
    )
    g.add_argument(
        "--host",
        dest="host_flag",
        type=str,
        default="",
        metavar="TYPE",
        help=(
            "Attach to a host acquisition system and nest this session inside it. "
            "TYPE is the backend name (e.g. openephys); its address is the host "
            "file's services.<TYPE>.url (or --host-set services.<TYPE>.url=URL)."
        ),
    )
    g.add_argument(
        "--force-standalone",
        dest="force_standalone",
        action="store_true",
        default=False,
        help=(
            "When --host is also set and the host cannot be reached, continue "
            "as a standalone session instead of aborting. Without this flag, a "
            "--host attach failure is a hard error."
        ),
    )
    g.add_argument(
        "--camera-failure",
        dest="camera_failure",
        choices=["raise", "continue"],
        default="",
        help=(
            "What a camera failing at preflight or start does to this run: 'raise' "
            "stops the cameras and aborts, 'continue' records the failure and runs "
            "on. Default: the config's settings.cameras.failure (raise when unset)."
        ),
    )


def _add_config_args(
    parser, *, files: bool = True, state: bool = True, host_set: bool = True
):
    """The schema 3 config of a command: the tree, the run's own files, host values."""
    g = parser.add_argument_group(
        "Configuration",
        "The config is a schema 3 config tree (-cd, else the host file's "
        "paths.config), the run's own files (-f), or both. Every file is read and "
        "its machines, setups, subjects, tasks and procedures are found by name. "
        "Host facts (paths, service endpoints, secrets) come from the host file "
        "(MSW_MACHINE_CONFIG, else ~/.msw-machine.yaml). A v2 config tree is "
        "refused: run msw config migrate.",
    )
    g.add_argument(
        "-cd",
        "--config-dir",
        type=str,
        default="",
        dest="config_dir",
        metavar="DIR",
        help="Schema 3 config tree (default: the host file's paths.config)",
    )
    if files:
        g.add_argument(
            "-f",
            "--file",
            action="append",
            default=[],
            dest="files",
            metavar="FILE",
            help="A config file of this run (repeatable), loaded after the tree in "
            "the order given: it may define or override any machine, setup, subject, "
            "task or procedure, hold the run: section and carry a subject's state; "
            "provenance names it cli:-f[n]. Without a tree the config comes from "
            "these files alone, and one of them must be the alias table (the tree's "
            ".msw/aliases.yaml). A file that a config file references (a camera "
            "config) is read relative to the file that names it",
        )
    if state:
        g.add_argument(
            "--state-to",
            choices=("tree", "return"),
            default=None,
            dest="state_to",
            help="Where the run's state updates (subject state, valve calibrations) "
            "go: tree (the config tree's state/) or return (nothing on disk; the "
            "session YAML's state_return holds the updated state and its revision). "
            "Default: the host file's policy.state_write, else tree with a tree, "
            "return without",
        )
    if not host_set:
        return
    g.add_argument(
        "--host-set",
        action="append",
        default=[],
        dest="host_set",
        metavar="KEY=VALUE",
        help="Host value for this run only, merged over the host file (repeatable): "
        "paths.<name>=VALUE or services.<service>.<key>=VALUE, e.g. "
        "paths.data=/mnt/scratch, services.labwatch.url=URL. Values are strings. "
        "Secrets (token ...) are never taken here: name them in the host file. "
        "bound.json records each key with origin cli:--host-set",
    )


def _add_task_mode_args(parser):
    g = parser.add_argument_group("Task settings")
    g.add_argument(
        "--mode",
        dest="task_mode",
        metavar="MODE",
        type=str,
        default="",
        help=(
            "The task's mode for this run (tasks.<task>.modes.<mode> in any config "
            "file, or the task package's), or a procedure's preset "
            "(procedures.<p>.presets.<preset>). A mode sits above the task's "
            "settings and below the setup, machine and subject overlays and -ts"
        ),
    )
    g.add_argument(
        "-ts",
        "--task-settings",
        metavar="KEY=VALUE",
        nargs="+",
        action="extend",  # -ts a=1 -ts b=2 keeps both
        dest="task_settings_overrides",
        default=[],
        help=(
            "Settings of this run, above every config level (repeatable; later "
            "wins), recorded in run.json (request.sets, provenance cli:--set). KEY "
            "is a schema 3 settings path, with or without the leading settings.: a "
            "core one (barcode.bit_duration_s) or the task's own (reward.amount, "
            "the same as tasks.<task>.reward.amount); or a key as the task "
            "package names it (n_max_trials, barcode.bit_duration_ms), converted "
            "through the alias table. A list is [a, b] (-ts record_cameras=[top]). "
            "A value of the wrong kind, an unknown key and a package key with no "
            "schema 3 setting are refused. "
            "Example: -ts stop.max_trials.value=200 -ts barcode.bit_duration_s=0.03"
        ),
    )


def _add_meta_args(parser):
    g = parser.add_argument_group("Metadata")
    g.add_argument(
        "--meta",
        metavar="KEY=VALUE",
        nargs="+",
        action="extend",
        dest="metadata_list",
        default=[],
        help="Free-form metadata, recorded in the acquisition manifest "
        "(repeatable). Example: --meta phase=presleep cohort=1",
    )
    g.add_argument(
        "--meta-experimenter",
        type=str,
        default="",
        dest="experimenter",
        help="Experimenter name or initials (shorthand for --meta experimenter=NAME)",
    )


def _add_dev_args(parser):
    g = parser.add_argument_group("Development")
    g.add_argument(
        "-l",
        "--log-level",
        dest="log_level",
        type=str,
        default="INFO",
        help="Log level (INFO, DEBUG, WARNING, …)",
    )
    g.add_argument(
        "-lf",
        "--log-file",
        dest="log_file",
        type=str,
        default="",
        help="Override central log file path (default: auto-rotated in ~/.murineshiftwork/logs/)",
    )
    g.add_argument(
        "-d",
        "--debug",
        dest="debug",
        action="store_true",
        default=False,
        help="Enable debug mode (sets log level to DEBUG; a failed precheck "
        "warns instead of refusing the run)",
    )
    g.add_argument(
        "--simulate",
        dest="simulate",
        action="store_true",
        default=False,
        help=(
            "Hardware-free run: stand-in Bpod and devices, no cameras, no sound "
            "device, no host acquisition attach, no service contacted (no Open "
            "Ephys status, no LabWatch connect or session push); ports need not "
            "exist. The state updates are recorded, never applied"
        ),
    )


#: commands of the v2 config layout with no schema 3 meaning: each prints one line
RETIRED = (
    "retired with the v2 config layout; schema 3 trees are written by msw config "
    "migrate"
)


def run_retired(command: str = "", subcommand: str = "", **_) -> None:
    name = " ".join(p for p in (command, subcommand) if p)
    print(f"msw {name}: {RETIRED}", file=sys.stderr)
    sys.exit(1)


def _add_retired(sub_parsers, name: str) -> None:
    """A command kept only to say it is retired (any arguments are taken)."""
    p = sub_parsers.add_parser(
        name, help=f"Retired: {RETIRED}", add_help=False, prefix_chars="\x00"
    )
    p.add_argument("rest", nargs="*", help=SUPPRESS)  # no prefix: options too
    p.set_defaults(func=run_retired)


def make_subparser_init(sub_parsers):
    p = sub_parsers.add_parser(
        "init",
        help="Write this machine's host file (~/.msw-machine.yaml)",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Writes the schema 3 host file: the machine this host is, its paths
            (config tree, data directory, others), service endpoints, camera agent
            addresses, secret references and run policy. Asks for the machine, the
            config tree and the data directory when not given and a terminal is
            attached. The file is validated before it is written, and never
            written inside a config tree.

            A secret's value is never written: --secret SERVICE.KEY=NAME writes
            {secret: NAME}, and the file ends with how to define secrets.NAME on
            this host ({file: PATH} or {env: VARIABLE}).

            Examples:
              msw init --machine rig-a --config ~/msw-configs --data /data/msw
              msw init --machine rig-a --service labwatch.url=https://lw.example \\
                  --secret labwatch.token=labwatch_token \\
                  --camera-agent agent-a=http://agent-a.example:8876/api/v1
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    p.add_argument("--machine", type=str, default="", help="The machine this host is")
    p.add_argument(
        "-cd",
        "--config",
        type=str,
        default="",
        dest="config_dir",
        metavar="DIR",
        help="The config tree (paths.config)",
    )
    p.add_argument(
        "--data",
        type=str,
        default="",
        dest="data_dir",
        help="Data directory (paths.data)",
    )
    p.add_argument(
        "--path",
        action="append",
        default=[],
        dest="paths",
        metavar="NAME=VALUE",
        help="Another path (paths.NAME), e.g. bonsai_exe=C:/Bonsai/Bonsai.exe",
    )
    p.add_argument(
        "--service",
        action="append",
        default=[],
        dest="services",
        metavar="SERVICE.KEY=VALUE",
        help="A service endpoint, e.g. openephys.url=HOST:PORT (no secrets)",
    )
    p.add_argument(
        "--camera-agent",
        action="append",
        default=[],
        dest="camera_agents",
        metavar="AGENT=URL",
        help="A camera agent's API URL (services.camera_agents.AGENT.url)",
    )
    p.add_argument(
        "--secret",
        action="append",
        default=[],
        dest="secrets",
        metavar="SERVICE.KEY=NAME",
        help="A secret reference ({secret: NAME}), e.g. camera_agents.token=agent_token",
    )
    p.add_argument(
        "--state-write",
        choices=("tree", "return"),
        default="",
        dest="state_write",
        help="policy.state_write (default: left to the run)",
    )
    p.add_argument(
        "-o",
        "--output",
        type=str,
        default="",
        help="Write here instead (default: MSW_MACHINE_CONFIG, else ~/.msw-machine.yaml)",
    )
    p.add_argument("--force", action="store_true", default=False, help="Replace it")
    p.set_defaults(func=run_init)


def make_subparser_setup(sub_parsers):
    p = sub_parsers.add_parser(
        "setup",
        help="List, show and add setups of the config",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            list and show read the config the way msw run does (-cd or the host
            file's paths.config, then -f files). new writes setups/NAME.yaml in
            the config tree, after checking the tree loads with it; it never
            writes -f files or the host file.

            Examples:
              msw setup list --filter rig
              msw setup show setup-a
              msw setup new setup-b --machine rig-a --use bpod=bpod-1 --use box=box-a
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    p.add_argument(
        "subcommand",
        choices=["list", "show", "new", "create", "rename"],
        help="list | show NAME | new NAME --machine M (create and rename are "
        "refused with what to do instead)",
    )
    p.add_argument("name", nargs="?", default="", help="Setup name (show, new)")
    p.add_argument("--machine", type=str, default="", help="new: the setup's machine")
    p.add_argument(
        "--use",
        action="append",
        default=[],
        dest="uses",
        metavar="ROLE=NAME",
        help="new: the machine's device or box for a role (repeatable)",
    )
    p.add_argument(
        "--filter",
        type=str,
        default="",
        help="list: partial name match (case-insensitive)",
    )
    _add_config_args(p, state=False, host_set=False)
    p.set_defaults(func=run_setup)


def make_subparser_subject(sub_parsers):
    p = sub_parsers.add_parser(
        "subject",
        help="List, show and add subjects; set a subject's state",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            list and show read the config the way msw run does (-cd or the host
            file's paths.config, then -f files). A subject is keyed by its subject
            id; its folder name is built from the key and the identity fields the
            namespace in use declares. -s takes the key, the folder name or an
            alias. new writes subjects/SUBJECT_ID.yaml in the config tree, after
            checking the tree loads with it; given a folder name it splits it into
            the key and the fields with the namespace rule. set-state changes the
            subject's state the way a run with --state-to tree does: updates
            based on the subject's state revision, applied under state/.lock to
            the state/ file holding the subject (state/SUBJECT_ID.yaml). Neither
            writes -f files or the host file.

            Examples:
              msw subject list --filter s001
              msw subject new -s s001 --field animal_id=m0001 --field tag_id=001
              msw subject new -s s001_m0001_001 --project proj-a
              msw subject set-state -s s001 -t sequence \\
                  curriculum.levels.default.level=4
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    p.add_argument(
        "subcommand",
        choices=["list", "show", "new", "set-state", "add", "rename", "remove"],
        help="list | show | new | set-state (add, rename and remove are refused "
        "with what to do instead)",
    )
    p.add_argument(
        "values",
        nargs="*",
        metavar="KEY=VALUE",
        help="set-state: a dotted path in the task's state and its value (YAML)",
    )
    p.add_argument(
        "-s",
        "--subject",
        type=str,
        default="",
        help="Subject: its key (subject id), folder name or an alias; new: the "
        "subject id or a folder name",
    )
    p.add_argument(
        "-t", "--task", type=str, default="", help="set-state: the task whose state"
    )
    p.add_argument(
        "--field",
        action="append",
        default=[],
        dest="fields",
        metavar="NAME=VALUE",
        help="new: an identity field the namespace declares (repeatable)",
    )
    p.add_argument(
        "--namespace",
        type=str,
        default="",
        metavar="REF",
        help="Namespace whose folder names the subject commands use: a built-in "
        "name (msw) or a spec file; default: the one the tree's machines and "
        "setups name",
    )
    p.add_argument("--project", type=str, default="", help="new: project")
    p.add_argument("--experiment", type=str, default="", help="new: experiment")
    p.add_argument("--comment", type=str, default="", help="new: comment")
    p.add_argument(
        "--filter",
        type=str,
        default="",
        help="list: partial name match (case-insensitive)",
    )
    _add_config_args(p, state=False, host_set=False)
    p.set_defaults(func=run_subject)


#: internal run arguments the runner still reads, without a command-line flag: ports
#: come from the bound devices, task and camera files from the config
_RUN_INTERNAL_DEFAULTS = {
    "serial_port_bpod": "",
    "serial_port_pulsepal": "",
    "serial_port_scale": "",
    "serial_port_stage": "",
    "config_file_task": "",
    "config_file_camera": "",
}

#: ``msw run`` flags that no longer exist, with what replaces them
REMOVED_RUN_FLAGS = {
    "--v3": "the tree is -cd DIR, or the host file's paths.config",
    "--v3-file": "a file of the run is -f FILE",
    "--v3-migrate": "the alias table ships in the tree (.msw/aliases.yaml); a run "
    "from files alone takes it as one of its -f files",
    "--task-mode": "the mode is --mode",
    "-m": "metadata is --meta",
    "-b": "ports come from the machine's devices (port_by_path); for one run use "
    "an -f overlay",
    "--port-bpod": "ports come from the machine's devices; for one run use an -f "
    "overlay",
    "-p": "ports come from the machine's devices; for one run use an -f overlay",
    "--port-pulsepal": "ports come from the machine's devices; for one run use an -f "
    "overlay",
    "--port-scale": "ports come from the machine's devices; for one run use an -f "
    "overlay",
    "--port-stage": "ports come from the machine's devices; for one run use an -f "
    "overlay",
    "-ct": "task settings come from the config and the task package; for one run "
    "use -ts or an -f overlay",
    "--config-file-task": "task settings come from the config and the task package; "
    "for one run use -ts or an -f overlay",
    "-cc": "camera configs are referenced by the cameras device in the config",
    "--config-file-camera": "camera configs are referenced by the cameras device in "
    "the config",
}


def _add_push_arg(parser):
    parser.add_argument(
        "--push",
        dest="push",
        action="store_true",
        default=False,
        help=(
            "With --simulate: reach the machine's services as a real run does "
            "(the LabWatch connect check and the session push, marked simulated); "
            "Open Ephys is still not contacted"
        ),
    )


def make_subparser_run(sub_parsers):
    examples = dedent(
        f"""Examples:
    msw run --setup setup-x -t task_name -s subject_name
        (the tree from the host file's paths.config)
    msw run -cd TREE --setup setup-x -t task_name -s subject_name --simulate
        (another tree; no hardware opened)
    msw run --setup setup-x -t task_name -s subject_name -f overlay.yaml \\
        -ts stop.max_trials.value=200 -ts barcode.bit_duration_s=0.03 \\
        --mode mode_name --meta phase=presleep
        (the tree, then this run's file, then settings of this run)
    msw run -f config.yaml -f TREE/.msw/aliases.yaml -f state.yaml \\
        --setup setup-x -t task_name -s subject_name
        (no tree: the config, the alias table and the subject's state from
        files; the state is returned, nothing is written)
    msw run --setup setup-x -t task_name -s subject_name \\
        --host-set paths.data=/mnt/scratch
        (a host value for this run only; the host file unchanged)
    msw run --setup setup-x -t flush [--mode fill]
        (flush: without --mode every valve the box declares opens at once, in
        parallel; the presets fill, wash and test open the box's valves one
        after another, splitting the preset's total time across them; no preset
        opens all valves at once)

Reward substance: a port's substance is recorded, never a reason to refuse. Flush,
the valve actions and the calibrations do not compare it, so a line can be primed
with a new liquid before its valve is calibrated; another run warns in one line
when a port's substance is not its valve calibration's, and run.json records it
(prechecks).

Exit codes: 0 completed, 1 failed or refused, 3 completed degraded (video asked for
under camera failure 'continue', no camera recorded), 4 completed with partial camera
loss (same, but some cameras recorded and some did not; the log warning names them),
130 stopped (Ctrl+C).

Available tasks:
{available_tasks}
"""
    )
    p = sub_parsers.add_parser(
        "run",
        description="Run a task or procedure on a setup of this host, from a schema 3 "
        "config. The run's start log names the config, where the state goes and "
        "every essential parameter a later level overrode. Before the session "
        "starts, every device and service the run needs is checked in parallel and "
        "shown as one table; a required check that fails refuses the run (msw "
        "hardware check runs the same checks alone). run.json and bound.json in the "
        "session folder record the resolved and the bound run, run.json also the "
        "prechecks.",
        help="Run a task",
        epilog=examples + _CREDIT_EPILOG,
        formatter_class=ArgparseFormatter,
    )
    _add_session_args(p)
    _add_config_args(p)
    _add_task_mode_args(p)
    _add_meta_args(p)
    _add_dev_args(p)
    _add_push_arg(p)
    p.set_defaults(func=run_task, **_RUN_INTERNAL_DEFAULTS)


def make_subparser_calibration(sub_parsers):
    p = sub_parsers.add_parser(
        "calibration",
        help="Valve calibrations of the config (plot)",
        epilog=_CREDIT_EPILOG,
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Valve calibrations, read from the schema 3 config as msw run reads it.
            Calibrations are state: state/machines.<machine>.yaml holds them per
            box and valve; the machine file only declares each valve.

            plot: one PDF per box with calibrated valves, its points and the
            curve a run uses (the stored fit, else a fit of the points).

            A calibration is measured by a run of a calibration procedure
            (msw run -t _calibration_liquid_static); its result goes where the
            run's state goes (--state-to), and a simulated run never writes it.
            """
        ),
    )
    p.add_argument(
        "action",
        choices=["plot"],
        help="plot: save valve calibration curves as PDF, one per box",
    )
    p.add_argument(
        "--setup",
        type=str,
        default="",
        help="Plot the box this setup uses (default: every box)",
    )
    p.add_argument(
        "--machine",
        type=str,
        default="",
        help="Plot every box of this machine (default: every box)",
    )
    p.add_argument(
        "--out",
        dest="output_dir",
        type=str,
        default=".",
        help="Output directory for PDF files",
    )
    p.add_argument(
        "-cd",
        "--config-dir",
        dest="config_dir",
        type=str,
        default="",
        metavar="DIR",
        help="Schema 3 config tree (default: the host file's paths.config)",
    )
    p.add_argument(
        "-f",
        "--file",
        action="append",
        default=[],
        dest="files",
        metavar="FILE",
        help="A config file loaded after the tree (repeatable), e.g. a state file "
        "holding calibrations",
    )
    p.set_defaults(func=run_calibration)


class _RemovedFlag(Action):
    """A flag a command no longer takes: one line naming what replaces it, exit 2."""

    def __init__(self, option_strings, dest, **kwargs):
        kwargs.pop("nargs", None)
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.exit(
            2,
            f"{parser.prog}: {option_string} was removed; "
            f"{REMOVED_RUN_FLAGS[option_string]}\n",
        )


def make_subparser_action(sub_parsers):
    p = sub_parsers.add_parser(
        "action",
        help="Run one valve action on a setup's Bpod (pulse, flush)",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Run one valve action on the Bpod a setup uses.

            The config is read as msw run reads it. The Bpod and its port come from
            the setup's machine; the valve must be one the setup's box declares; a
            volume (volume_ul) is turned into an open time through the valve's
            calibration in force (the config's state/machines.<machine>.yaml).
            A live session on the setup refuses the action. --simulate opens
            nothing and prints what would happen. The port's reward substance is
            not compared with the calibration's: prime a line with a new liquid
            here before calibrating it.

            Actions and parameters (KEY=VALUE):
              valve_pulse  valve_id=N, duration_s (0.025) or volume_ul,
                           n_pulses (1), inter_pulse_s (0.150)
              valve_flush  valve_id=N, duration_s (0.050) or volume_ul,
                           n_pulses (200), inter_pulse_s (0.100)

            The device is the setup's role (bpod) or the machine's device name.

            Examples:
              msw action --setup setup-1 bpod valve_pulse valve_id=1 duration_s=0.025
              msw action --setup setup-1 bpod valve_pulse valve_id=1 volume_ul=2 n_pulses=5
              msw action --setup setup-1 bpod valve_flush valve_id=3 --simulate
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    p.add_argument(
        "--setup",
        type=str,
        required=True,
        help="Setup name, as defined in the config (setups.<name>)",
    )
    for flag in ("-b", "--port-bpod"):
        p.add_argument(flag, action=_RemovedFlag, help=SUPPRESS)
    p.add_argument(
        "device",
        type=str,
        help="The setup's Bpod: its role (bpod) or the machine's device name",
    )
    p.add_argument(
        "action",
        type=str,
        help="valve_pulse or valve_flush",
    )
    p.add_argument(
        "params",
        nargs="*",
        metavar="KEY=VALUE",
        help="Action parameters (valve_id=1 duration_s=0.025, or volume_ul=2)",
    )
    _add_config_args(p, state=False)
    _add_dev_args(p)
    p.set_defaults(func=run_action)


def make_subparser_post(sub_parsers):
    p = sub_parsers.add_parser(
        "post",
        help="Post-acquisition data pipeline commands",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Post-acquisition pipeline utilities.

            Commands:
              msw post clean   Remove noise-event rows from .msw.csv files.

            Examples:
              msw post clean --data-dir /mnt/maindata/data
              msw post clean --data-dir /mnt/maindata/data --event Port4 --dry-run
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    sub = p.add_subparsers(metavar="subcommand", dest="subcommand")
    sub.required = True

    # --- clean ---
    pc = sub.add_parser(
        "clean",
        help="Remove noise-event rows from .msw.csv files",
        formatter_class=ArgparseFormatter,
        epilog=_CREDIT_EPILOG,
    )
    pc.add_argument(
        "--data-dir",
        required=True,
        dest="data_dir",
        help="Root directory to search for .msw.csv files",
    )
    pc.add_argument(
        "--event",
        default="Port4",
        help="Event name to remove from CSV rows (default: Port4)",
    )
    pc.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        dest="dry_run",
        help="Show which files would be modified without changing anything",
    )
    pc.set_defaults(func=run_post_clean)


def make_subparser_config(sub_parsers):
    p = sub_parsers.add_parser(
        "config",
        help="Check, inspect and migrate the config",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Schema 3 config: validate, show and where read the config the way
            msw run does (-cd or the host file's paths.config, then -f files)
            and bind nothing, so they work for any machine's setup.

            Commands:
              msw config validate [--setup S] [-t T [-s SUBJ] [--mode M]]
                                               Report every problem, with file:line
              msw config show --setup S [-t T -s SUBJ --mode M -ts K=V]
                                               A run's resolved values and where
                                               each was set
              msw config where KEY             Every file and level writing KEY
              msw config migrate <v2 dir> --map M --aliases A [--write DIR]
                                               Plan (or write) the schema 3 tree of
                                               a v2 tree
              msw config equivalence <v3 dir> <baseline> --map M --aliases A
                                               Compare a migrated tree with a v2
                                               baseline
              msw config check-subjects [--v2 DIR] [--golden DIR] [--data DIR]
                                               Every subject builds the folder
                                               name it had

            Examples:
              msw config validate -t sequence --setup setup-a
              msw config show --setup setup-a -t sequence -s s001_m0001 --mode probe
              msw config where reward.amount
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    sub = p.add_subparsers(metavar="subcommand", dest="subcommand")
    sub.required = True

    pv = sub.add_parser(
        "validate",
        help="Report every problem of the config, each with its file and line",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Checks each file on its own (YAML, schema version, sections, the
            single-owner rule); when all pass, the whole document (unique names,
            protected keys, endpoints, shapes, installed packages' claims), the
            task packages against the alias table and a check run of every setup
            (or --setup). With -t, every run of that task on those setups and on
            every subject (or -s) is resolved as msw run resolves it, settings the
            task would not see included. Nothing is bound: setups of any machine
            are checked.

            Exit codes: 0 no problem, 1 a problem.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    _add_config_args(pv, state=False, host_set=False)
    pv.add_argument("--setup", type=str, default="", help="Check this setup only")
    pv.add_argument(
        "-s",
        "--subject",
        type=str,
        default="",
        help="With -t: check runs of this subject only (default: every subject)",
    )
    pv.add_argument(
        "-t", "--task", type=str, default="", help="Also check the runs of this task"
    )
    pv.add_argument(
        "--mode",
        dest="task_mode",
        type=str,
        default="",
        metavar="MODE",
        help="With -t: the task's mode (or a procedure's preset)",
    )
    pv.add_argument(
        "--json", action="store_true", dest="as_json", help="Print the report as JSON"
    )
    pv.set_defaults(func=run_config_validate)

    psh = sub.add_parser(
        "show",
        help="A run's resolved values, each with the level, file and line that set it",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Resolves the run msw run would resolve for --setup, -t, -s and --mode
            (and -ts), without binding, and prints every value with the level,
            file and line that set it, then the essential parameters a later
            level overrode (the table msw run prints at its start). Without -t:
            the setup's check run (machine and setup levels).
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    _add_config_args(psh, state=False, host_set=False)
    psh.add_argument("--setup", type=str, default="", help="Setup name")
    psh.add_argument(
        "-s",
        "--subject",
        type=str,
        default="_test_subject",
        help="Subject of a task run: its key, folder name or an alias",
    )
    psh.add_argument("-t", "--task", type=str, default="", help="Task or procedure")
    _add_task_mode_args(psh)
    psh.add_argument(
        "--key",
        type=str,
        default="",
        help="Show only this key and the keys under it (settings.tasks.sequence)",
    )
    psh.add_argument(
        "--json", action="store_true", dest="as_json", help="Print as JSON"
    )
    psh.set_defaults(func=run_config_show)

    pw = sub.add_parser(
        "where",
        help="Every file and level that writes a key, and the packages' defaults",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            KEY as msw config show prints it (settings.tasks.sequence.reward.amount),
            without the leading settings. (barcode.bit_duration_s), or as a file
            writes it (tasks.sequence.settings.reward.amount,
            machines.rig-a.devices.bpod.port). Lists each file:line, the level it
            applies at, the key as written and its value; a value a later -f file
            replaced says so. Exit 1 when nothing writes it.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pw.add_argument("key", help="Dotted key")
    _add_config_args(pw, state=False, host_set=False)
    pw.add_argument("--json", action="store_true", dest="as_json", help="Print as JSON")
    pw.set_defaults(func=run_config_where)

    pb = sub.add_parser(
        "bundle",
        help="Write one run's config (files, alias table, map) into one file for "
        "msw run -f",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Resolves the run of --setup, -t, -s and --mode and writes every file it
            reads (tree and -f files, state, the camera configs its devices
            reference), the alias table and the map into FILE, each with its
            sha256. msw run -f FILE runs from it alone: no tree, the host file's
            paths.config is not read, and state updates are returned, not
            written. Mode and -ts stay arguments of the run.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    _add_config_args(pb, state=False, host_set=False)
    pb.add_argument("--setup", type=str, default="", help="Setup name")
    pb.add_argument(
        "-s",
        "--subject",
        type=str,
        default="_test_subject",
        help="Subject: its key, folder name or an alias; the bundle names the key",
    )
    pb.add_argument("-t", "--task", type=str, default="", help="Task or procedure")
    pb.add_argument(
        "--mode",
        dest="task_mode",
        type=str,
        default="",
        metavar="MODE",
        help="The task's mode (a procedure's preset) the run will use",
    )
    pb.add_argument("-o", "--output", type=str, default="", help="The bundle file")
    pb.set_defaults(func=run_config_bundle)

    for name in ("upgrade", "migrate-subjects"):
        _add_retired(sub, name)

    pmg = sub.add_parser(
        "migrate",
        help="Plan, or write, the schema 3 config tree of a v2 config tree",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Read a v2 config tree (setups/, subjects/, tasks/) with a migration map
            and a key alias table, and print what the schema 3 tree would hold. With
            --write the tree is written into an empty directory; every fragment is
            loaded by the strict schema 3 loader first. The tree keeps a copy of
            the rules in .msw/ (aliases.yaml, map.yaml and their hashes in
            migrate.yaml), which runs read.

            Host-specific values (executable paths, service and camera agent
            addresses, secret names) go to one host file per machine, in --hosts DIR
            (default: <tree>.hosts beside the tree), never into the tree. Each is
            what the rig copies to ~/.msw-machine.yaml; what it still needs by hand
            (data path, an address, where a secret comes from) is printed per
            machine and listed at the file's end.

            --update TREE regenerates an existing schema 3 tree in place and keeps
            the state its runs wrote: per subject task block and per valve
            calibration the newer of the tree and v2 wins (by its timestamp; the
            tree on a tie). Each choice is printed. Files that would not change are
            not rewritten. A calibration migrate wrote (provenance source
            migrated) takes the substance the map's port line names now; one a
            calibration run measured keeps its own.

            Migrate the v2 tree of the branch the rigs commit to (a checkout of
            main), with the rules from another checkout.

            Refused, with the file and key named: a key the alias table does not
            cover, a shared key set differently per task at one setup or subject, a
            setup value that a site task file overrides in schema 3, an unresolved
            barcode relocation, a map entry the v2 files contradict, uncommitted
            changes in the v2 files.

            Exit codes: 0 plan clean (and written), 1 refused or invalid, 2 usage.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pmg.add_argument("v2_dir", help="The v2 config tree (a clean checkout)")
    pmg.add_argument("--map", required=True, dest="map_file", help="Migration map YAML")
    pmg.add_argument(
        "--aliases", required=True, dest="aliases_file", help="Key alias table YAML"
    )
    pmg.add_argument(
        "--write", default="", metavar="DIR", help="Write the tree into DIR (empty)"
    )
    pmg.add_argument(
        "--update",
        default="",
        metavar="TREE",
        help="Regenerate the schema 3 tree TREE in place, keeping its newer state/",
    )
    pmg.add_argument(
        "--hosts",
        default="",
        metavar="DIR",
        help="Write the host files here (default: <tree>.hosts)",
    )
    pmg.add_argument(
        "--extra-subjects",
        action="append",
        default=[],
        dest="extra_subjects",
        metavar="DIR",
        help="Also migrate the subject files in DIR (retired subjects), for checks",
    )
    pmg.add_argument(
        "--namespace",
        default="msw",
        metavar="NAME",
        help="Built-in namespace written on every machine; its subject rule splits "
        "the v2 subject names (default: msw)",
    )
    pmg.add_argument(
        "--allow-dirty",
        action="store_true",
        dest="allow_dirty",
        help="Migrate although the v2 files have uncommitted changes",
    )
    pmg.add_argument(
        "--notes", action="store_true", dest="show_notes", help="List every note"
    )
    pmg.set_defaults(func=run_config_migrate)

    peq = sub.add_parser(
        "equivalence",
        help="Compare a migrated schema 3 tree with a v2 resolved-settings baseline",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            For every record of the baseline (<task>/<mode>/<setup>/<subject>.json),
            resolve the same combination of the schema 3 tree and rebuild each v2 key
            through the alias table. Differences listed in the map's
            expected_differences are expected; any other is unexpected. Task package
            level 0 comes from each installed task's task.v3.yaml, or --task-dir (a
            package without one: its v2 task.yaml through the alias table).

            Exit codes: 0 no unexpected differences, 1 unexpected differences, 2 usage.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    peq.add_argument("v3_dir", help="The schema 3 tree written by migrate")
    peq.add_argument("baseline", help="The extracted v2 baseline directory")
    peq.add_argument("--map", required=True, dest="map_file", help="Migration map YAML")
    peq.add_argument(
        "--aliases", required=True, dest="aliases_file", help="Key alias table YAML"
    )
    peq.add_argument(
        "--task-dir",
        action="append",
        default=[],
        dest="task_dirs",
        metavar="DIR",
        help="Directory of <task>/task.v3.yaml package level 0 (before installed ones)",
    )
    peq.add_argument(
        "--hosts",
        default="",
        metavar="DIR",
        help="The host files migrate wrote (host paths for the bind rules)",
    )
    peq.add_argument("--report", default="", help="Write the Markdown report here")
    peq.add_argument(
        "--json", default="", dest="as_json", help="Write the counts as JSON here"
    )
    peq.add_argument("--title", default="Equivalence report", help="Report title")
    peq.set_defaults(func=run_config_equivalence)

    def _resolve_args(p):  # type: ignore[no-untyped-def]
        p.add_argument(
            "--baseline", required=True, help="Extracted v2 baseline: the combinations"
        )
        p.add_argument(
            "--map", required=True, dest="map_file", help="Migration map YAML"
        )
        p.add_argument(
            "--aliases", required=True, dest="aliases_file", help="Key alias table YAML"
        )
        p.add_argument(
            "--task-dir",
            action="append",
            default=[],
            dest="task_dirs",
            metavar="DIR",
            help="Directory of <task>/task.v3.yaml package level 0 (before installed ones)",
        )
        p.add_argument(
            "--hosts",
            default="",
            metavar="DIR",
            help="The host files migrate wrote (host paths for the bind rules)",
        )

    pdiff = sub.add_parser(
        "diff",
        help="Which runs, and which values in them, differ between two schema 3 trees",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Resolve every combination of the baseline (setup, subject, task, mode)
            on both trees, with each task package's level 0, and list the runs that
            changed, broke or now resolve, with every value that differs.

            Exit codes: 0 no run differs, 1 runs differ, 2 usage.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pdiff.add_argument("before", help="Schema 3 tree before the edit")
    pdiff.add_argument("after", help="Schema 3 tree after the edit")
    _resolve_args(pdiff)
    pdiff.add_argument("--json", default="", dest="as_json", help="Write the runs here")
    pdiff.set_defaults(func=run_config_diff)

    pcs = sub.add_parser(
        "check-subjects",
        help="Check that every subject builds the folder name it had",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            A subject is keyed by its subject id; its folder name is built from
            the key and the identity fields by a namespace: --namespace, else the
            one the config's machines and setups name (several: give
            --namespace). A subject that builds no name under it is a mismatch.
            For each
            source given, every subject name in it (a folder name) must be built
            by a subject of the config. A name the namespace splits into a key of
            the config, or whose subject id migrate kept, but that the subject
            does not build, is a mismatch; other names (archived, test folders)
            are counted as not in the tree. --data only lists the folders.

            Exit codes: 0 no mismatch, 1 a mismatch, 2 usage.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    _add_config_args(pcs, state=False, host_set=False)
    pcs.add_argument(
        "--v2", default="", dest="v2_dir", metavar="DIR", help="A v2 config tree"
    )
    pcs.add_argument(
        "--golden",
        default="",
        dest="golden_dir",
        metavar="DIR",
        help="An extracted v2 resolved-settings baseline",
    )
    pcs.add_argument(
        "--data",
        default="",
        dest="data_dir",
        metavar="DIR",
        help="A data directory (its subject folders are listed, nothing is read)",
    )
    pcs.add_argument(
        "--namespace",
        default="",
        metavar="REF",
        help="Namespace that builds the folder names: a built-in name (msw) or a "
        "spec file; default: the one the tree's machines and setups name",
    )
    pcs.set_defaults(func=run_config_check_subjects)

    pedits = sub.add_parser(
        "edits",
        help="Check that each listed edit to a schema 3 tree reaches only its runs",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Apply each edit of the list alone to a copy of the tree and compare the
            runs before and after: every changed run must match the edit's
            expect.runs, change only its expect.leaves, with an expect.status. The
            other runs are compared over a subset holding every (setup, task, mode)
            and (subject, task) at least once; --all compares every one.

            Exit codes: 0 every edit as expected, 1 an edit is not, 2 usage.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pedits.add_argument("tree", help="Schema 3 tree")
    pedits.add_argument("edits_file", help="YAML list of edits with expectations")
    _resolve_args(pedits)
    pedits.add_argument(
        "--all", action="store_true", dest="every", help="Compare every combination"
    )
    pedits.set_defaults(func=run_config_edits)


def make_subparser_cameras(sub_parsers):
    p = sub_parsers.add_parser(
        "cameras",
        help="Check the cameras of a setup",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Camera utilities.

            Commands:
              msw cameras check <setup>              Preflight every camera group
                                                     (or --setup <setup>)
              msw cameras check <setup> -t <task>    Only the groups a run of the task starts
              msw cameras check <setup> --dry-run    What would be checked; contacts nothing
              msw cameras reset --setup <setup>      End recordings left running on the cameras

            The check loads, configures and preflights the camera backends and never
            records; no Bpod or other device is needed. Every camera is reported
            whatever the setup's camera_failure policy. Only the secrets the
            cameras use (the camera agents' token) must be set on this host.

            Exit codes: 0 every camera ready, 1 a camera missing or failed,
            2 a config error (unknown backend, settings refused, missing RCE ensemble
            YAML or Bonsai executable).

            Examples:
              msw cameras check rig1
              msw cameras check rig1 --task sequence --json
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    sub = p.add_subparsers(metavar="subcommand", dest="subcommand")
    sub.required = True
    pc = sub.add_parser(
        "check",
        help="Preflight the cameras of a setup without starting a run",
        formatter_class=ArgparseFormatter,
        epilog=_CREDIT_EPILOG,
    )
    pc.add_argument(
        "setup",
        type=str,
        nargs="?",
        default="",
        help="Setup name, as defined in the config (setups.<name>)",
    )
    pc.add_argument(
        "--setup",
        type=str,
        default="",
        dest="setup_flag",
        help="Setup name, as an option (same as the positional setup)",
    )
    pc.add_argument(
        "-t",
        "--task",
        type=str,
        default="",
        help="Check only the groups a run of this task starts (record_video, "
        "record_cameras, record: always); default: every group",
    )
    pc.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print the per-group and per-camera results as JSON",
    )
    pc.add_argument(
        "-o",
        "--out-path",
        type=str,
        default="",
        dest="out_path",
        help="Data dir the camera configs are written under, as msw run -o "
        "(default: the host file's paths.data)",
    )
    pc.add_argument(
        "-s",
        "--subject",
        type=str,
        default="",
        help="With --task: the subject whose run is checked (default "
        "_test_subject); its settings may choose cameras",
    )
    pc.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Resolve the config and print the groups, units, camera agents and "
        "their addresses that would be checked, and the secrets bound for them; "
        "contact nothing",
    )
    _add_config_args(pc, state=False)
    pc.set_defaults(func=run_cameras_check)

    pr = sub.add_parser(
        "reset",
        help="End recordings a dead session left running on the cameras",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Per camera group: load and configure the backend and, when it supports
            reset, end any recording its units hold and save what they recorded.
            Backends without reset are listed as 'no reset'.

            Exit codes: 0 every reset camera ok, 1 a camera failed to reset,
            2 a config error or an msw-plugin-api without ResettableCameraBackend.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pr.add_argument(
        "--setup",
        type=str,
        required=True,
        help="Setup name, as defined in the config (setups.<name>)",
    )
    pr.add_argument(
        "--json", action="store_true", dest="as_json", help="Print results as JSON"
    )
    pr.add_argument(
        "-o",
        "--out-path",
        type=str,
        default="",
        dest="out_path",
        help="Data dir the camera configs are written under, as msw run -o "
        "(default: the host file's paths.data)",
    )
    _add_config_args(pr, state=False)
    pr.set_defaults(func=run_cameras_reset)


def make_subparser_doctor(sub_parsers):
    p = sub_parsers.add_parser(
        "doctor",
        help="Check that this install and host can run (and a setup's hardware)",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            One report, each check ok/warn/fail/skip: python and platform, msw-core
            and msw plugin versions, every msw entry point loads, task extras whose
            packages are missing, the host file, the schema 3 config (read as msw
            run reads it: -cd or the host file's paths.config, and -f), the host's
            machine in it, the namespace its runs use (the setup's, else its
            machine's) and where it is named, every secret referenced is defined
            on this host, and
            msw-open-ephys when the machine declares an openephys service.

            With --setup (unless --skip-hardware): 'msw hardware check' of the
            setup, one line per check, and 'msw cameras check' of the setup.

            Exit codes: 0 no check failed, 1 a check failed, 2 the config or the
            setup not found.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    p.add_argument(
        "--setup",
        type=str,
        default="",
        help="Setup whose hardware is checked (setups.<name>); without it only "
        "the install, host file and config are checked",
    )
    p.add_argument(
        "--skip-hardware",
        action="store_true",
        dest="skip_hardware",
        help="With --setup: skip the hardware and camera checks",
    )
    p.add_argument(
        "--json", action="store_true", dest="as_json", help="Print the report as JSON"
    )
    p.add_argument(
        "-o",
        "--out-path",
        type=str,
        default="",
        dest="out_path",
        help="Data dir checked, as msw run -o (default: the host file's paths.data)",
    )
    _add_config_args(p, state=False)
    p.set_defaults(func=run_doctor)


def make_subparser_hardware(sub_parsers):
    p = sub_parsers.add_parser(
        "hardware",
        help="Check the devices and services of a setup",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Hardware utilities.

            Commands:
              msw hardware check <setup>              Every device and service of
                                                      the setup (or --setup <setup>)
              msw hardware check <setup> -t <task>    What a run of the task needs
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    sub = p.add_subparsers(metavar="subcommand", dest="subcommand")
    sub.required = True
    pc = sub.add_parser(
        "check",
        help="The prechecks of msw run, without starting a run",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            The checks msw run makes before it starts, for a setup, in parallel,
            each with a timeout, as one table (device, check, result, time,
            detail). Serial devices are opened and closed, the sound device
            looked up, camera groups configured and their agents asked for their
            status, Open Ephys and the other services with an address reached, the
            data dir written to and its free space read, the secrets found.

            Without --task every device and service of the setup is checked; with
            it, what a run of the task opens (its required devices, its sound
            device, the cameras it starts). A device link this host lacks is a
            failed check. Optional checks (a service such as labwatch, a camera
            under camera_failure 'continue') only warn.

            Exit codes: 0 no required check failed, 1 a required check failed or
            this host cannot bind the setup, 2 a config error.

            Examples:
              msw hardware check rig1
              msw hardware check rig1 -t sequence --json
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pc.add_argument(
        "setup",
        type=str,
        nargs="?",
        default="",
        help="Setup name, as defined in the config (setups.<name>)",
    )
    pc.add_argument(
        "--setup",
        type=str,
        default="",
        dest="setup_flag",
        help="Setup name, as an option (same as the positional setup)",
    )
    pc.add_argument(
        "-t",
        "--task",
        type=str,
        default="",
        help="Check what a run of this task needs; default: the whole setup",
    )
    pc.add_argument(
        "-s",
        "--subject",
        type=str,
        default="",
        help="With --task: the subject of the run (default _test_subject)",
    )
    pc.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print the results as JSON (the prechecks block run.json records)",
    )
    pc.add_argument(
        "-o",
        "--out-path",
        type=str,
        default="",
        dest="out_path",
        help="Data dir checked, as msw run -o (default: the host file's paths.data)",
    )
    _add_config_args(pc, state=False)
    pc.set_defaults(func=run_hardware_check)


def make_subparser_configs(sub_parsers):
    _add_retired(sub_parsers, "configs")


def make_subparser_tasks(sub_parsers):
    p = sub_parsers.add_parser(
        "tasks",
        help="Inspect the installed tasks and their modes",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Task utilities. They work with the installed task packages alone; with
            a config (-cd, the host file's paths.config, -f files, read as msw run
            reads them) list and modes also show what the config defines.

            Commands:
              msw tasks list                     List installed tasks
              msw tasks defaults <task_name>     Print the package's task.v3.yaml
              msw tasks modes <task_name>        List the modes --mode accepts

            Examples:
              msw tasks list
              msw tasks list --filter opto
              msw tasks defaults optotagging
              msw tasks modes sequence -cd ~/msw-configs
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    sub = p.add_subparsers(metavar="subcommand", dest="subcommand")
    sub.required = True

    # --- list ---
    pl = sub.add_parser(
        "list",
        help="List installed tasks; with a config, what it defines too",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            Installed tasks by group. With a config, a task the config defines
            settings for is marked [config], one the config's alias table cannot
            run is marked [not in the alias table], and tasks the config defines
            that are not installed are listed apart.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pl.add_argument(
        "--filter",
        type=str,
        default="",
        help="Filter by partial name (case-insensitive)",
    )
    _add_config_args(pl, state=False, host_set=False)
    pl.set_defaults(func=run_tasks_list)

    # --- defaults ---
    pd = sub.add_parser(
        "defaults",
        help="Print the package's level 0 (task.v3.yaml, else task.yaml) for a task",
        formatter_class=ArgparseFormatter,
        epilog=_CREDIT_EPILOG,
    )
    pd.add_argument("task", type=str, help="Task name or unique substring")
    pd.set_defaults(func=run_tasks_defaults)

    # --- modes ---
    pm = sub.add_parser(
        "modes",
        help="List the modes --mode accepts for a task",
        formatter_class=ArgparseFormatter,
        description=dedent(
            """\
            The installed package's modes, with the keys each sets as the package
            names them; with a config also the modes it defines
            (tasks.<task>.modes, a procedure's procedures.<p>.presets), each with
            its file and line and its schema 3 keys. A mode both define applies
            the package's mode with the config's on top.
            """
        ),
        epilog=_CREDIT_EPILOG,
    )
    pm.add_argument("task", type=str, help="Task name or unique substring")
    _add_config_args(pm, state=False, host_set=False)
    pm.set_defaults(func=run_tasks_modes)

    _add_retired(sub, "init-configs")


def parse_args(args=None):
    main_parser = ArgumentParser(
        prog="msw",
        description=(
            "Murine Shift Work (msw): behavioural task acquisition with hardware support.\n\n"
            + msw_version_banner()
        ),
        epilog=_CREDIT_EPILOG,
        formatter_class=ArgparseFormatter,
    )
    main_parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=msw_version_banner(),
        help="Show the installed msw-* package versions and exit",
    )
    sub_parsers = main_parser.add_subparsers(metavar="command", dest="command")
    sub_parsers.required = True
    make_subparser_init(sub_parsers)
    make_subparser_setup(sub_parsers)
    make_subparser_subject(sub_parsers)
    make_subparser_run(sub_parsers)
    make_subparser_calibration(sub_parsers)
    make_subparser_action(sub_parsers)
    make_subparser_post(sub_parsers)
    make_subparser_tasks(sub_parsers)
    make_subparser_config(sub_parsers)
    make_subparser_configs(sub_parsers)
    make_subparser_cameras(sub_parsers)
    make_subparser_doctor(sub_parsers)
    make_subparser_hardware(sub_parsers)

    # Load plugin subcommands registered under the "msw.cli" entry-point group.
    # Each plugin calls register(sub_parsers) to add its own subparser(s).
    # This is how msw-flir-bonsai adds "msw flir", msw-oe adds "msw oe", etc.
    # Plugins not installed simply have no entry point: no error, no subcommand.
    try:
        from importlib.metadata import entry_points as _entry_points

        for _ep in _entry_points(group="msw.cli"):
            try:
                _ep.load()(sub_parsers)
            except Exception as _exc:
                import logging as _logging

                _logging.debug(
                    "msw.cli plugin %r failed to register: %s", _ep.name, _exc
                )
    except (ImportError, OSError, ValueError) as _exc:
        import logging as _logging

        _logging.warning("msw.cli plugin discovery failed: %s", _exc)

    parsed_args = main_parser.parse_args(args=args)
    return parsed_args.__dict__
