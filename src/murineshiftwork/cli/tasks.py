"""msw tasks subcommand handlers: list, defaults, modes."""

import importlib
import logging
import sys
from collections.abc import Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from murineshiftwork.logic.config.ini import read_task_modes

# ---------------------------------------------------------------------------
# Task YAML schema


class TaskYamlSchema(BaseModel):
    """Top-level structure expected in every task.yaml.

    ``session_type`` and ``version`` drive the v4 session folder name.
    Both are optional; missing values fall back to the task name and no
    version suffix respectively, for backward compatibility with tasks
    that pre-date v4.
    """

    session_type: str = ""
    version: int = 0
    default: dict = {}
    mode: dict = {}

    model_config = ConfigDict(extra="allow")


def validate_task_yaml(task_name: str, data: dict) -> TaskYamlSchema:
    """Validate task.yaml structure; return schema with defaults filled in.

    Logs a debug message if ``session_type`` or ``version`` are absent so
    that the gap is visible without being fatal (backward compat).
    """
    try:
        schema = TaskYamlSchema(**data)
    except ValidationError as exc:
        logging.warning("task '%s' task.yaml has schema errors: %s", task_name, exc)
        return TaskYamlSchema()
    if not schema.session_type:
        logging.debug(
            "task '%s' task.yaml missing 'session_type'; session folder uses task name",
            task_name,
        )
    if not schema.version:
        logging.debug(
            "task '%s' task.yaml missing 'version'; no version suffix on session folder",
            task_name,
        )
    return schema


# ---------------------------------------------------------------------------
# Task discovery


def list_available_tasks(detailed=False):
    """Return available task names.

    Bundled tasks are discovered by filesystem scan: no registration needed.
    External task packages register via the ``msw.tasks`` entry-point group;
    those are merged in additively (bundled tasks take precedence on name clash).

    detailed=True returns {name: task_dir_path} instead of a list of names.
    """
    result = _list_tasks_filesystem(detailed=True)

    for ep in entry_points(group="msw.tasks"):
        if ep.name not in result:
            try:
                mod = importlib.import_module(ep.value)
                assert mod.__file__ is not None
                result[ep.name] = Path(mod.__file__).parent
            except Exception:
                logging.debug("msw.tasks entry point %r failed to load", ep.name)

    return result if detailed else sorted(result.keys())


def _list_tasks_filesystem(detailed=False):
    """Filesystem scan fallback: used when no msw.tasks entry points are registered."""
    try:
        import murineshiftwork.tasks as _tasks_pkg

        tasks_dirs = (
            [Path(p) for p in _tasks_pkg.__path__]
            if hasattr(_tasks_pkg, "__path__")
            else []
        )
    except ImportError:
        tasks_dirs = []

    if not tasks_dirs:
        try:
            import murineshiftwork

            tasks_dirs = [Path(p) / "tasks" for p in murineshiftwork.__path__]
        except ImportError:
            return {} if detailed else []

    summary = {}
    for tasks_dir in tasks_dirs:
        if not tasks_dir.exists():
            continue
        for item in sorted(tasks_dir.iterdir()):
            if (
                item.is_dir()
                and (
                    not item.name.startswith("_")
                    or item.name.startswith("_test_")
                    or item.name.startswith("_calibration_")
                )
                and (item / "task.py").exists()
                and item.name not in summary
            ):
                summary[item.name] = item

    return summary if detailed else list(summary.keys())


def find_task_by_name(task_name=None, ignore_error=True):
    available_tasks = list_available_tasks()
    if task_name in available_tasks:
        return task_name
    found = [x for x in available_tasks if task_name in x]
    if len(found) == 1:
        return found[0]
    if len(found) == 0:
        return None
    msg = f"Task name '{task_name}' matches multiple tasks: {sorted(found)}: selecting {sorted(found)[0]}"
    logging.debug(msg)
    if ignore_error:
        return sorted(found)[0]
    raise ValueError(msg)


def load_task_module(task_name: str):
    """Import the module for a task, using entry points when available."""
    eps = {ep.name: ep for ep in entry_points(group="msw.tasks")}
    if task_name in eps:
        return importlib.import_module(eps[task_name].value)
    return importlib.import_module(f"murineshiftwork.tasks.{task_name}.task")


# ---------------------------------------------------------------------------
# Subcommand handlers


def _task_yaml_path(task_name: str) -> Path:
    """The package's level-0 file: ``task.v3.yaml``, else its v2 ``task.yaml``."""
    mod = load_task_module(task_name)
    assert mod.__file__ is not None
    here = Path(mod.__file__).parent
    level0 = here / "task.v3.yaml"
    return level0 if level0.is_file() else here / "task.yaml"


def _package_modes(path: Path) -> dict[str, list[str]]:
    """The package's modes and the keys each sets, as its level-0 file names them: a
    ``task.v3.yaml``'s ``tasks.<t>.modes`` (a procedure's ``procedures.<p>.presets``)
    with dotted schema 3 keys, a v2 ``task.yaml``'s ``mode`` with its flat keys."""
    if path.name != "task.v3.yaml":
        modes = read_task_modes(str(path)) if path.exists() else {}
        return {str(m): sorted(b or {}) for m, b in modes.items()}
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: dict[str, list[str]] = {}
    for section, key in (("tasks", "modes"), ("procedures", "presets")):
        for block in (raw.get(section) or {}).values():
            for mode, body in ((block or {}).get(key) or {}).items():
                out[str(mode)] = sorted(_dotted_leaves(body or {}))
    return out


def _config(config_dir: str = "", files: Sequence[str] = ()) -> Any:
    """The schema 3 config a listing adds to the installed packages: the tree from
    ``-cd`` or the host file's ``paths.config``, and ``-f`` files, read as ``msw
    run`` reads them; ``None`` without either (installed packages only)."""
    from murineshiftwork.logic.config_source import config_source, host_config_dir
    from murineshiftwork.logic.run_v3 import V3Config

    if not config_dir and not files and not host_config_dir(strict=True):
        return None
    source = config_source(config_dir, files, need_aliases=False)
    return V3Config.from_source(source)


def run_tasks_list(filter="", config_dir="", files=(), **kwargs):
    """List the installed tasks; with a config, mark the ones it defines settings
    for and the ones its alias table cannot run, and name the tasks it defines that
    are not installed."""
    all_tasks = list_available_tasks()
    if filter:
        all_tasks = [t for t in all_tasks if filter.lower() in t.lower()]

    main = sorted(t for t in all_tasks if not t.startswith("_"))
    calibration = sorted(t for t in all_tasks if t.startswith("_calibration"))
    tests = sorted(t for t in all_tasks if t.startswith("_test"))

    config = _config(config_dir, files)
    defined: set[str] = set()
    runnable: set[str] | None = None
    if config is not None:
        document = config.bridge.document
        defined = set(document.tasks) | set(document.procedures)
        if config.migrate["aliases"]:
            runnable = set(config.bridge.packages)

    def tags(name: str) -> str:
        out = []
        if config is not None:
            procedure = config.bridge.table.procedure(name)
            if name in defined or procedure in defined:
                out.append("config")
        if runnable is not None and name not in runnable:
            out.append("not in the alias table")
        return f"  [{', '.join(out)}]" if out else ""

    for heading, group in (
        ("Tasks", main),
        ("Calibration", calibration),
        ("Tests", tests),
    ):
        if not group:
            continue
        print(f"\n{heading}:")
        for name in group:
            print(f"  {name}{tags(name)}")
    if config is not None:
        procedures = {config.bridge.table.procedure(t) for t in list_available_tasks()}
        missing = sorted(
            t
            for t in defined - set(list_available_tasks()) - procedures
            if not filter or filter.lower() in t.lower()
        )
        if missing:
            print("\nIn the config, not installed:")
            for name in missing:
                print(f"  {name}")
    print()


def run_tasks_defaults(task="", **kwargs):
    if not task:
        print(
            "Error: task name required. Usage: msw tasks defaults <task_name>",
            file=sys.stderr,
        )
        sys.exit(1)

    name = find_task_by_name(task_name=task)
    if name is None:
        available = sorted(list_available_tasks())
        print(
            f"Error: no task matching '{task}'. Available:\n"
            + "\n".join(f"  {t}" for t in available),
            file=sys.stderr,
        )
        sys.exit(1)

    yaml_path = _task_yaml_path(name)
    if not yaml_path.exists():
        print(
            f"Error: no task.v3.yaml or task.yaml found for '{name}' at "
            f"{yaml_path.parent}",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"# {name} :  {yaml_path}\n")
    print(yaml_path.read_text(encoding="utf-8"))


def _config_modes(config: Any, task: str) -> dict[str, tuple[str, list[str]]]:
    """The modes the config defines for ``task`` (a procedure's presets): mode to
    ``(file:line, keys it sets)``."""
    from murineshiftwork.config.frozen import thaw

    loaded = config.bridge.loaded
    procedure = config.bridge.table.procedure(task)
    head = (
        ("procedures", procedure, "presets") if procedure else ("tasks", task, "modes")
    )
    block: Any = thaw(loaded.raw)
    for key in head:
        block = block.get(key) if isinstance(block, dict) else None
    out = {}
    for mode, body in (block or {}).items():
        path = (*head, str(mode))
        label = next(
            (lbl for p, lbl in loaded.sources.items() if p[: len(path)] == path), ""
        )
        line = loaded.lines.get((label, path))
        keys = sorted(_dotted_leaves(body))
        out[str(mode)] = (f"{label}:{line}" if line else label, keys)
    return out


def _dotted_leaves(value: Any, prefix: str = "") -> list[str]:
    if isinstance(value, dict) and value:
        return [
            leaf
            for k, sub in value.items()
            for leaf in _dotted_leaves(sub, f"{prefix}{k}.")
        ]
    return [prefix.rstrip(".")] if prefix else []


def run_tasks_modes(task="", config_dir="", files=(), **kwargs):
    """Print the modes ``--mode`` accepts for a task.

    The installed package's modes (its ``task.v3.yaml``, else its v2 ``task.yaml``;
    keys as the file names them); with a config (``-cd``, the host file's ``paths.config``, ``-f``) also the
    modes the config defines (``tasks.<task>.modes``, a procedure's
    ``procedures.<p>.presets``), each with its file and line and its schema 3 keys.
    A mode both define is applied as the package's with the config's on top.
    """
    if not task:
        print(
            "Error: task name required. Usage: msw tasks modes <task_name>",
            file=sys.stderr,
        )
        sys.exit(1)

    name = find_task_by_name(task_name=task)
    if name is None:
        available = sorted(list_available_tasks())
        print(
            f"Error: no task matching '{task}'. Available:\n"
            + "\n".join(f"  {t}" for t in available),
            file=sys.stderr,
        )
        sys.exit(1)

    package = _package_modes(_task_yaml_path(name))
    config = _config(config_dir, files)
    defined = _config_modes(config, name) if config is not None else {}

    if not package and not defined:
        print(f"{name}: no named modes defined.")
        return

    print(f"\n{name} modes:\n")
    for mode_name in sorted(set(package) | set(defined)):
        if mode_name in package:
            keys = ", ".join(package[mode_name])
            print(f"  {mode_name:<30}  [package]  " + (f"sets: {keys}" if keys else ""))
        if mode_name in defined:
            where, leaves = defined[mode_name]
            keys = ", ".join(leaves)
            print(f"  {mode_name:<30}  [config {where}]  sets: {keys}")
    print()
