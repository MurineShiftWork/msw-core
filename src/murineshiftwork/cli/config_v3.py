"""``msw config validate``, ``show`` and ``where`` on a schema 3 config.

Each command reads the config the way ``msw run`` does
(:func:`~murineshiftwork.logic.config_source.config_source`: the tree from ``-cd`` or
the host file's ``paths.config``, then the ``-f`` files) and goes through the run's
own loader and resolve (:class:`~murineshiftwork.logic.run_v3.V3Config`), so what
they report is what a run would see. None of them binds: they work for any machine's
setup, on any host.

**validate** reports every problem it can find, each with its file and line:

1. each file alone: YAML syntax, schema version, top-level sections, the
   single-owner rule;
2. when every file passes: the whole document (unique names, protected keys,
   endpoints, shapes, the entity models, the claims of installed packages), the
   task packages against the alias table, and a check run of every setup (devices,
   uses, referenced camera configs);
3. with ``-t``: each run of that task on the setups and subjects named (all of
   them when not named), resolved as ``msw run`` resolves it, settings the task
   would not see included.

A later stage runs only when the earlier one passes: one broken file would
otherwise show up again as every name it defines being missing.

**show** prints the config schema version the run was resolved from (``3.<minor>``,
the highest any file declares), one run's resolved values, each with the level,
file and line that set it, and the essential-override table the run prints at its
start.

**where** lists every file and level that writes a key, as ``show`` names it
(``settings.tasks.sequence.reward.amount``) or as a file writes it
(``tasks.sequence.settings.reward.amount``), and the task packages' defaults.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from murineshiftwork.logic.config_source import ConfigSourceError

RUN_SUBJECT = "_test_subject"
"""The subject ``msw run`` uses when none is given (``-s``)."""

#: internal key path of a file's line map
KeyPath = tuple[str, ...]


class ConfigCommandError(ConfigSourceError):
    """A config command cannot do what it was asked (one line)."""


def _config(config_dir: str, files: Sequence[str], *, need_aliases: bool) -> Any:
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    source = config_source(config_dir, files, need_aliases=need_aliases)
    return V3Config.from_source(source)


# ---------------------------------------------------------------- validate


@dataclass
class Validation:
    """What ``msw config validate`` found."""

    files: int = 0
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)
    """What was checked beyond the files: setups and runs."""

    def add(self, error: BaseException | str, prefix: str = "") -> None:
        """One problem per line: a document error lists several, one per line
        after a count line; a YAML error is one, placed at its line."""
        cause: Any = getattr(error, "__cause__", None)
        mark = getattr(cause, "problem_mark", None)
        if mark is not None:
            label = str(error).split(":", 1)[0]
            what = " ".join(
                str(p)
                for p in (cause.context, cause.problem)
                if p  # type: ignore[union-attr]
            )
            self.problems.append(f"{prefix}{label}:{mark.line + 1}: {what}")
            return
        text = str(error).strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) > 1 and lines[0].startswith("config does not validate"):
            lines = lines[1:]  # the count line: each problem follows on its own
        else:
            lines = ["; ".join(lines)]
        self.problems += [f"{prefix}{line}" for line in lines]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": not self.problems,
            "files": self.files,
            "checked": self.checked,
            "problems": self.problems,
            "warnings": self.warnings,
        }


def _check_files(root: Any, files: Sequence[str], out: Validation) -> None:
    """Stage 1: each file on its own."""
    from pathlib import Path

    from murineshiftwork.config.errors import ConfigError
    from murineshiftwork.config.layered import (
        check_layered_fragment,
        place_fragment,
        source_kind,
    )
    from murineshiftwork.config.loader import labelled_files, read_files

    labelled = labelled_files(root, [Path(f) for f in files], None)
    out.files = len(labelled)
    for label, path in labelled:
        try:
            ((_, fragment),), lines, _ = read_files([(label, path)])
            body = check_layered_fragment(fragment, label)
            place_fragment(label, body, source_kind(label, None), lines.get(label))
        except (ConfigError, OSError, UnicodeDecodeError) as exc:
            out.add(exc)


def _combinations(
    config: Any, task: str, setups: Sequence[str], subjects: Sequence[str]
) -> Iterator[tuple[str, str]]:
    """The (setup, subject) pairs of a task's runs: a procedure runs once per setup,
    with the subject ``msw run`` gives it when none is named (it reads none)."""
    procedure = config.bridge.table.procedure(task)
    for setup in setups:
        for subject in (
            [subjects[0] if len(subjects) == 1 else RUN_SUBJECT]
            if procedure
            else subjects
        ):
            yield setup, subject


def validate(
    config_dir: str = "",
    files: Sequence[str] = (),
    *,
    setup: str = "",
    subject: str = "",
    task: str = "",
    mode: str = "",
) -> Validation:
    """Every problem of the config, and of the runs named (see the module doc)."""
    from murineshiftwork.config import ConfigError, RunRequest
    from murineshiftwork.config.layered_resolve import resolve_layered

    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import (
        RunV3Error,
        V3Config,
        _refuse_unmapped,
        check_run_kw,
    )

    if (subject or mode) and not task:
        raise ConfigCommandError("--subject and --mode check a run: give -t TASK too")
    out = Validation()
    source = config_source(config_dir, files, need_aliases=False)
    _check_files(source.root, source.files, out)
    if out.problems:
        return out
    if source.aliases is None:
        where = source.root or "the -f files"
        out.add(f"{where}: no alias table (.msw/aliases.yaml): msw run refuses it")
    try:
        config = V3Config.from_source(source)
    except (ConfigError, RunV3Error) as exc:
        out.add(exc)
        return out
    bridge = config.bridge
    out.warnings += [str(w) for w in bridge.loaded.warnings]
    out.problems += [f"task package: {p}" for p in bridge.problems]
    document = bridge.document
    if setup and setup not in document.setups:
        out.add(f"no setup {setup!r} in the config")
    if subject:
        # its key, folder name (under the namespace of a setup) or an alias
        key = None
        known = [setup] if setup in document.setups else sorted(document.setups)
        for name in known:
            with contextlib.suppress(ConfigError):  # the check run reports it
                key = key or bridge.subject_key(subject, name)
        if key is None:
            out.add(f"no subject {subject!r} in the config")
        subject = key or subject
    if task and task not in bridge.packages:
        out.add(f"no task {task!r} in the alias table")
    if out.problems:
        return out
    setups = [setup] if setup else sorted(document.setups)
    kw = check_run_kw(bridge)
    for name in setups:
        try:
            resolve_layered(bridge.loaded, RunRequest.check_run(name), **kw)
        except ConfigError as exc:
            out.add(exc, f"setup {name}: ")
        out.checked.append(f"setup {name}")
    if not task:
        return out
    subjects = [subject] if subject else sorted(document.subjects)
    for name, subj in _combinations(config, task, setups, subjects):
        combo = {"setup": name, "subject": subj, "task": task, "mode": mode or None}
        shown = "" if config.bridge.table.procedure(task) else subj
        label = "/".join(p for p in (name, shown, task, mode) if p)
        why = bridge.skip_reason(combo)
        if why:
            out.add(f"{label}: {why.replace('tree', 'config')}")
            continue
        try:
            run = bridge.resolution(combo).run
            _refuse_unmapped(bridge.table, task, run)
        except (ConfigError, RunV3Error) as exc:
            out.add(exc, f"{label}: ")
        out.checked.append(f"run {label}")
    return out


def run_config_validate(
    config_dir: str = "",
    files: Sequence[str] = (),
    setup: str = "",
    subject: str = "",
    task: str = "",
    task_mode: str = "",
    as_json: bool = False,
    **_: Any,
) -> None:
    """``msw config validate``: print what :func:`validate` found; exit 1 on any
    problem."""
    found = validate(
        config_dir,
        files,
        setup=setup,
        subject=subject,
        task=task,
        mode=task_mode,
    )
    if as_json:
        print(json.dumps(found.to_dict(), indent=2))
    else:
        for line in found.problems:
            print(f"error: {line}")
        for line in found.warnings:
            print(f"warning: {line}")
        checked = (
            f"; checked {len(found.checked)} setup(s)/run(s)" if found.checked else ""
        )
        verdict = (
            f"{len(found.problems)} problem(s)" if found.problems else "no problems"
        )
        print(f"{found.files} file(s){checked}: {verdict}")
    if found.problems:
        sys.exit(1)


# ---------------------------------------------------------------- show


def _dotted(pointer: str) -> str:
    return pointer.strip("/").replace("/", ".")


def _value_at(data: Any, pointer: str) -> Any:
    for part in pointer.strip("/").split("/"):
        if isinstance(data, Mapping):
            data = data.get(part)
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data


def _origin(source: Any) -> str:
    where = source.file or source.origin or ""
    if where and source.line:
        where = f"{where}:{source.line}"
    return f"{source.level or '-'} {where}".strip()


def _resolution(
    config: Any,
    setup: str,
    subject: str,
    task: str,
    mode: str,
    task_settings: Sequence[str],
) -> Any:
    """The resolution ``msw run`` would make, without binding (any machine's setup);
    without a task, the setup's check run (machine and setup levels)."""
    from murineshiftwork.config import RunRequest
    from murineshiftwork.config.layered_resolve import resolve_layered

    from murineshiftwork.logic.run_v3 import (
        RunV3Error,
        check_run_kw,
        check_set_types,
        refuse_unmapped,
        task_settings_request,
    )

    bridge = config.bridge
    if setup not in bridge.document.setups:
        raise RunV3Error(f"no setup {setup!r} in the config")
    if not task:
        if task_settings or mode:
            raise ConfigCommandError("-ts and --mode need -t TASK")
        return resolve_layered(
            bridge.loaded, RunRequest.check_run(setup), **check_run_kw(bridge)
        )
    combo = {"setup": setup, "subject": subject, "task": task, "mode": mode or None}
    why = bridge.skip_reason(combo)
    if why:
        raise RunV3Error(f"{setup}/{subject}/{task}: {why.replace('tree', 'config')}")
    request = task_settings_request(bridge, combo, task_settings, files=config.files)
    check_set_types(bridge, task, request)
    resolution = bridge.resolution(combo, request=request)
    # the -ts keys msw run refuses; a key set in the tree is shown, msw run names it
    refuse_unmapped(bridge.table, task, resolution.run, level="run")
    return resolution


def run_config_show(
    config_dir: str = "",
    files: Sequence[str] = (),
    setup: str = "",
    subject: str = "",
    task: str = "",
    task_mode: str = "",
    task_settings_overrides: Sequence[str] = (),
    key: str = "",
    as_json: bool = False,
    **_: Any,
) -> None:
    """``msw config show``: the resolved values of one run with their provenance,
    then the essential overrides the run reports."""
    from murineshiftwork.config.frozen import thaw
    from murineshiftwork.config.schema import schema_text

    from murineshiftwork.logic.run_v3 import print_overrides

    if not setup:
        raise ConfigCommandError("give the setup: --setup NAME")
    config = _config(config_dir, files, need_aliases=bool(task))
    resolution = _resolution(
        config, setup, subject, task, task_mode, task_settings_overrides
    )
    run = resolution.run
    data = thaw(run.model_dump(mode="json"))
    prefix = key.removeprefix("/").replace("/", ".")
    rows = []
    for pointer, source in sorted(run.provenance.items()):
        dotted = _dotted(pointer)
        if not source.level or (
            source.level == "run" and not pointer.startswith("/settings/")
        ):
            continue  # the run's own bookkeeping (ids, names), not a config value
        if pointer.startswith("/namespace/content/"):
            continue  # the spec itself: named once, below
        if prefix and not (dotted == prefix or dotted.startswith(prefix + ".")):
            continue
        rows.append((dotted, _value_at(data, pointer), source))
    ns = run.namespace
    ns_from = run.provenance.get("/namespace/ref")
    if as_json:
        print(
            json.dumps(
                {
                    "config_schema": schema_text(run.config_schema_minor),
                    "namespace": None
                    if ns is None
                    else {
                        "ref": ns.ref,
                        "name": ns.name,
                        "version": ns.version,
                        "source": ns.source,
                        "sha256": ns.sha256,
                        "from": _origin(ns_from) if ns_from else None,
                    },
                    "values": [
                        {
                            "key": dotted,
                            "value": value,
                            "level": source.level,
                            "file": source.file or source.origin,
                            "line": source.line,
                        }
                        for dotted, value, source in rows
                    ],
                    "overrides": [
                        {
                            "key": _dotted(o.pointer),
                            "value": thaw(o.value),
                            "from": _origin(o.origin),
                            "replaced": [_origin(r) for r in o.replaced],
                        }
                        for o in resolution.overrides
                    ],
                },
                indent=2,
                default=str,
            )
        )
        return
    if task:
        who = "" if run.subject is None else f" subject {run.subject.name}"
        print(f"setup {setup}{who}: {'procedure' if run.procedure else 'task'} {task}")
    else:
        print(f"setup {setup}: check run (machine and setup levels)")
    if task_mode:
        print(f"mode {task_mode}")
    print(f"config schema {schema_text(run.config_schema_minor)}")
    if ns is not None:
        where = f" [{_origin(ns_from)}]" if ns_from else ""
        print(
            f"namespace {ns.name}@{ns.version}: {ns.ref!r}{where}, {ns.source}, "
            f"sha256 {ns.sha256}"
        )
    width = min(max((len(d) for d, _, _ in rows), default=0), 60)
    for dotted, value, source in rows:
        shown = json.dumps(value, default=str)
        print(f"{dotted:<{width}} = {shown}  [{_origin(source)}]")
    print_overrides(resolution.overrides)


# ---------------------------------------------------------------- where


_OWNER_LEVEL = {"machines": "machine", "setups": "setup", "subjects": "subject"}


def run_key(path: KeyPath) -> tuple[str, str] | None:
    """The key a run names (as ``msw config show`` prints it) and the level, of an
    internal key path of the master document; None for a path no run reads under
    another name."""
    head = path[0] if path else ""
    if head in _OWNER_LEVEL and len(path) > 2:
        level = f"{_OWNER_LEVEL[head]} {path[1]}"
        rest = path[2:]
        if rest[0] == "settings":
            return ".".join(("settings", *rest[1:])), level
        if (
            rest[0] in ("tasks", "procedures")
            and len(rest) > 2
            and rest[2] == "settings"
        ):
            return ".".join(("settings", rest[0], rest[1], *rest[3:])), level
        if head == "subjects" and rest[0] == "state":
            return ".".join(("state", *rest[1:])), f"state {path[1]}"
        return None
    if head in ("tasks", "procedures") and len(path) > 2:
        if path[2] == "settings":
            return ".".join(("settings", head, path[1], *path[3:])), head[:-1]
        if path[2] in ("modes", "presets") and len(path) > 3:
            kind = "mode" if path[2] == "modes" else "preset"
            return ".".join(("settings", head, path[1], *path[4:])), f"{kind} {path[3]}"
    if head == "run" and len(path) > 1 and path[1] == "settings":
        return ".".join(("settings", *path[2:])), "run"
    return None


def _wanted(key: str) -> tuple[KeyPath, ...]:
    """The forms a key may be given in (``*`` stands for any one key): as ``show``
    names it; without the leading ``settings.``; relative to a task's or a
    procedure's block (``stop.max_trials``, as ``-ts`` takes it); or as a task or
    procedure file writes it."""
    parts = tuple(key.strip().strip(".").split("."))
    forms = {parts}
    if parts[0] not in ("settings", "state"):
        forms.add(("settings", *parts))
        forms.add(("settings", "tasks", "*", *parts))
        forms.add(("settings", "procedures", "*", *parts))
    if (
        len(parts) > 2
        and parts[0] in ("tasks", "procedures")
        and parts[2] == "settings"
    ):
        forms.add(("settings", parts[0], parts[1], *parts[3:]))
    return tuple(sorted(forms))


def _matches(name: str, forms: Sequence[KeyPath]) -> bool:
    """Whether dotted ``name`` is a form or lies under one."""
    parts = name.split(".")
    return any(
        len(parts) >= len(form)
        and all(f in ("*", p) for f, p in zip(form, parts, strict=False))
        for form in forms
    )


def _leaves(value: Any, path: KeyPath) -> Iterator[tuple[KeyPath, Any]]:
    if isinstance(value, Mapping) and value:
        for k, sub in value.items():
            yield from _leaves(sub, (*path, str(k)))
    else:
        yield path, value


def where(
    key: str, config_dir: str = "", files: Sequence[str] = ()
) -> list[tuple[str, str, str, Any]]:
    """Every place that writes ``key`` or a key under it: ``(where, level,
    written key, value)``, in load order, then the task packages' defaults."""
    from murineshiftwork.config.frozen import thaw

    config = _config(config_dir, files, need_aliases=False)
    loaded = config.bridge.loaded
    forms = _wanted(key)
    by_label: dict[str, list[tuple[KeyPath, int]]] = {}
    for (label, path), line in loaded.lines.items():
        by_label.setdefault(label, []).append((path, line))
    out: list[tuple[str, str, str, Any]] = []
    for label in loaded.files:
        entries = by_label.get(label, [])
        paths = {p for p, _ in entries}
        for path, line in sorted(entries, key=lambda e: e[1]):
            if any(len(p) > len(path) and p[: len(path)] == path for p in paths):
                continue  # a mapping: its leaves are listed
            named = run_key(path)
            raw = ".".join(path)
            if not (_matches(raw, forms) or (named and _matches(named[0], forms))):
                continue
            level = (
                named[1]
                if named
                else f"{_OWNER_LEVEL[path[0]]} {path[1]}"
                if path[0] in _OWNER_LEVEL and len(path) > 1
                else path[0]
            )
            written = ".".join(loaded.written_key(label, path))
            if loaded.sources.get(path) == label:
                value = thaw(_value_at(loaded.raw, "/".join(path)))
            else:
                value = f"<replaced by {loaded.sources.get(path, 'a later file')}>"
            out.append((f"{label}:{line}", level, written, value))
    for task, pkg in sorted(config.bridge.packages.items()):
        for path, value in _leaves(thaw(pkg.settings), ("settings",)):
            name = ".".join(path)
            if _matches(name, forms):
                out.append((f"package {task}", "defaults", name, value))
    return out


def run_config_where(
    key: str = "",
    config_dir: str = "",
    files: Sequence[str] = (),
    as_json: bool = False,
    **_: Any,
) -> None:
    """``msw config where KEY``: print :func:`where`; exit 1 when nothing writes it."""
    found = where(key, config_dir, files)
    if as_json:
        print(
            json.dumps(
                [
                    {"where": w, "level": lvl, "key": k, "value": v}
                    for w, lvl, k, v in found
                ],
                indent=2,
                default=str,
            )
        )
    else:
        for w, level, written, value in found:
            print(f"{w}  {level}  {written} = {json.dumps(value, default=str)}")
    if not found:
        print(f"{key}: no file or package default writes it", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------- bundle


def run_config_bundle(
    config_dir: str = "",
    files: Sequence[str] = (),
    setup: str = "",
    subject: str = "",
    task: str = "",
    task_mode: str = "",
    output: str = "",
    **_: Any,
) -> None:
    """``msw config bundle``: write the source bundle of one run
    (:mod:`~murineshiftwork.logic.bundle`)."""
    from pathlib import Path

    from murineshiftwork.logic.bundle import BundleError, dump, make_bundle

    if not setup or not task or not output:
        raise ConfigCommandError("give the run and the file: --setup S -t T -o FILE")
    config = _config(config_dir, files, need_aliases=True)
    resolution = _resolution(config, setup, subject, task, task_mode, ())
    run = {"setup": setup, "task": task}
    if resolution.run.subject is not None:
        run["subject"] = resolution.run.subject.name  # the key: a bundle names no other
    if task_mode:
        run["mode"] = task_mode
    try:
        doc = make_bundle(config, resolution, run)
    except BundleError as exc:
        raise ConfigCommandError(str(exc)) from exc
    path = Path(output)
    if path.exists():
        raise ConfigCommandError(f"{path} exists; choose another file")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dump(doc), encoding="utf-8")
    except OSError as exc:
        raise ConfigCommandError(f"{path}: cannot write the bundle: {exc}") from None
    kinds: dict[str, int] = {}
    for entry in doc["entries"]:
        kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
    counts = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    print(
        f"wrote {path}: {counts}, the alias table"
        + (" and map" if "map" in doc else "")
    )
