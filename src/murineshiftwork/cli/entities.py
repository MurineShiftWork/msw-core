"""``msw setup`` and ``msw subject`` on a schema 3 config.

The listings (``list``, ``show``) read the config the way ``msw run`` does
(:func:`~murineshiftwork.logic.config_source.config_source`): the tree from ``-cd``
or the host file's ``paths.config``, then the ``-f`` files.

The writers change the config tree and nothing else, never the host file:

- ``setup new`` writes ``setups/<name>.yaml``, ``subject new``
  ``subjects/<name>.yaml``: one new file holding one new owner. The tree is loaded
  with the new file before anything is written, so a file that would not load is
  refused, not written.
- ``subject set-state`` changes a subject's state the way a run with ``--state-to
  tree`` does: state updates with the subject's state revision as their basis,
  applied under ``state/.lock`` to the ``state/`` file that holds the subject
  (``output.FilesConnector.apply_state``).

A writer refuses, in one line, when where it would write is not clear: ``-f`` files
(they are the run's, not the tree), a name the config already defines, a file that
exists, a subject whose state lives outside ``state/``.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from murineshiftwork.logic.config_source import ConfigSourceError

#: first line of a file a writer creates
WRITTEN_BY = "# Written by `msw {command} new`; edit it like any other config file.\n"


class EntityCommandError(ConfigSourceError):
    """A setup or subject command refused (one line)."""


def _config(config_dir: str, files: Sequence[str]) -> Any:
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    return V3Config.from_source(config_source(config_dir, files, need_aliases=False))


def _tree(command: str, config_dir: str, files: Sequence[str]) -> Any:
    """The config of a writer: a tree, no ``-f`` files."""
    if files:
        raise EntityCommandError(
            f"msw {command} writes the config tree; -f files are a run's own and are "
            "not written: leave out -f"
        )
    config = _config(config_dir, ())
    if config.root is None:
        raise EntityCommandError(f"msw {command}: no config tree to write to")
    return config


def _defined_at(config: Any, section: str, name: str) -> str:
    """``file:line`` of the entry defining ``section.name``."""
    loaded = config.bridge.loaded
    for label in loaded.files:
        line = loaded.lines.get((label, (section, name)))
        if line is not None:
            return f"{label}:{line}"
    return "?"


def _matching(names: Sequence[str], text: str) -> list[str]:
    return sorted(n for n in names if text.lower() in n.lower())


def _write_new(
    config: Any, rel: str, command: str, body: dict[str, Any], setup: str = ""
) -> Path:
    """Write a new tree file after loading the tree with it (and resolving a check
    run of ``setup``, whose devices only a resolve checks).

    Raises:
        EntityCommandError: the file exists, or the tree would not load with it.
    """
    from murineshiftwork.config import ConfigError, RunRequest
    from murineshiftwork.config.layered import load_layered
    from murineshiftwork.config.layered_resolve import resolve_layered
    from murineshiftwork.config.resolve import file_reference_loader

    from murineshiftwork.logic.run_v3 import check_run_kw

    root: Path = config.root
    path = root / rel
    if path.exists():
        raise EntityCommandError(f"{path} exists; choose another name")
    text = WRITTEN_BY.format(command=command) + yaml.safe_dump(
        {"schema_version": 3, **body}, sort_keys=False, allow_unicode=True
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(text, encoding="utf-8")
        loaded = load_layered(root)
        if setup:
            kw = check_run_kw(config.bridge)
            kw["load_reference"] = file_reference_loader(root)
            resolve_layered(loaded, RunRequest.check_run(setup), **kw)
    except ConfigError as exc:
        path.unlink(missing_ok=True)
        raise EntityCommandError(f"not written: {exc}".replace("\n", " ")) from exc
    return path


# ---------------------------------------------------------------- setup


def _setup_new(config: Any, name: str, machine: str, uses: Sequence[str]) -> Path:
    from murineshiftwork.config.ids import new_entity_id

    document = config.bridge.document
    if name in document.setups:
        raise EntityCommandError(
            f"setup {name!r} is defined in {_defined_at(config, 'setups', name)}"
        )
    if not machine:
        raise EntityCommandError("give the setup's machine: --machine NAME")
    if machine not in document.machines:
        known = ", ".join(sorted(document.machines)) or "none"
        raise EntityCommandError(f"no machine {machine!r} in the config ({known})")
    roles: dict[str, str] = {}
    for item in uses:
        role, sep, entity = item.partition("=")
        if not sep or not role or not entity:
            raise EntityCommandError(f"--use {item}: ROLE=NAME expected (bpod=bpod-1)")
        roles[role.strip()] = entity.strip()
    entry: dict[str, Any] = {"id": new_entity_id("setup"), "machine": machine}
    if roles:
        entry["uses"] = roles
    return _write_new(
        config, f"setups/{name}.yaml", "setup", {"setups": {name: entry}}, setup=name
    )


#: subcommands that do not exist for schema 3, with what to do instead
_SETUP_REFUSED = {
    "create": "it is msw setup new NAME --machine M",
    "rename": "a setup's name is what runs and their records name it by; define the "
    "new setup with msw setup new and remove the old file from the tree",
}


def run_setup(
    subcommand: str = "",
    name: str = "",
    machine: str = "",
    uses: Sequence[str] = (),
    filter: str = "",
    config_dir: str = "",
    files: Sequence[str] = (),
    **_: Any,
) -> None:
    """``msw setup list | show NAME | new NAME --machine M [--use ROLE=NAME ...]``."""
    if subcommand in _SETUP_REFUSED:
        raise EntityCommandError(
            f"msw setup {subcommand}: {_SETUP_REFUSED[subcommand]}"
        )
    if subcommand == "new":
        if not name:
            raise EntityCommandError("give the setup's name: msw setup new NAME")
        path = _setup_new(_tree("setup", config_dir, files), name, machine, uses)
        print(f"wrote {path}")
        return
    config = _config(config_dir, files)
    setups = config.bridge.document.setups
    if subcommand == "list":
        for setup in _matching(list(setups), filter):
            entry = setups[setup]
            uses_text = ", ".join(f"{r}={e}" for r, e in sorted(entry.uses.items()))
            print(
                f"{setup:<20} machine {entry.machine:<16} {uses_text}  "
                f"[{_defined_at(config, 'setups', setup)}]"
            )
        return
    if subcommand == "show":
        if name not in setups:
            raise EntityCommandError(f"no setup {name!r} in the config")
        entry = setups[name].model_dump(mode="json", exclude_none=True)
        print(f"# {_defined_at(config, 'setups', name)}")
        print(yaml.safe_dump({name: entry}, sort_keys=False).rstrip())
        machine_entry = config.bridge.document.machines.get(entry["machine"])
        devices = machine_entry.devices if machine_entry is not None else {}
        for role, entity in sorted(entry.get("uses", {}).items()):
            device = devices.get(entity)
            kind = getattr(device, "type", None) if device is not None else None
            print(f"# uses {role}: {entity}" + (f" ({kind})" if kind else ""))
        return
    raise EntityCommandError(f"msw setup: unknown subcommand {subcommand!r}")


# ---------------------------------------------------------------- subject


def _subject_new(
    config: Any,
    name: str,
    fields: Sequence[str],
    project: str,
    experiment: str,
    comment: str,
) -> tuple[Path, str]:
    """Write ``subjects/<subject_id>.yaml``; return its path and folder name.

    ``name`` is the subject id, or a folder name the namespace in use splits into
    the subject id and its fields. ``fields`` are ``NAME=VALUE`` identity fields the
    namespace declares; the tree load checks them.
    """
    from murineshiftwork.config import subject_dir_of
    from murineshiftwork.config.ids import check_subject_key, new_entity_id
    from murineshiftwork.namespace.paths import split_subject_dir

    given: dict[str, str] = {}
    for item in fields:
        field, sep, value = item.partition("=")
        if not sep or not field.strip() or not value.strip():
            raise EntityCommandError(f"--field {item}: NAME=VALUE expected")
        given[field.strip()] = value.strip()
    key, split = name, {}
    try:
        check_subject_key(name)
    except ValueError as exc:
        try:
            key, split = split_subject_dir(name)
        except ValueError:
            raise EntityCommandError(str(exc)) from None
    for field, value in split.items():
        if given.get(field, value) != value:
            raise EntityCommandError(
                f"{field} is {value} in {name}; --field {field}={given[field]} differs"
            )
    if key in config.bridge.document.subjects:
        raise EntityCommandError(
            f"subject {key!r} is defined in {_defined_at(config, 'subjects', key)}"
        )
    identity: dict[str, Any] = {**split, **given}
    identity.update(
        registered=datetime.now().isoformat(timespec="seconds"),
        project=project,
        experiment=experiment,
        comment=comment,
    )
    entry = {"id": new_entity_id("subject"), "identity": identity}
    path = _write_new(
        config, f"subjects/{key}.yaml", "subject", {"subjects": {key: entry}}
    )
    from murineshiftwork.config import Identity

    return path, subject_dir_of(key, Identity.model_validate(identity))


def find_subject(config: Any, name: str) -> str:
    """The key of the subject ``name`` selects: its key, its folder name or an
    alias; says so when the name is not the key.

    Raises:
        UnknownNameError: no subject answers to ``name`` (names the nearest).
    """
    from murineshiftwork.config import find_subject as find

    match = find(config.bridge.document.subjects, name)
    if match.kind != "key":
        print(f"{name} is subject {match.key} ({match.kind})", file=sys.stderr)
    return match.key


def _state_value(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return text


def state_updates(
    config: Any, subject: str, task: str, items: Sequence[str], *, run_id: str
) -> list[Any]:
    """The state updates that set ``items`` (``KEY=VALUE``, KEY a dotted path in the
    task's state) for ``subject``, based on its state revision. A key whose block
    holds ``updated`` gets ``updated`` set to now too, as a run's save does.

    Raises:
        EntityCommandError: the subject or task is unknown, the subject's state is
            not in a ``state/`` file of the tree, or an item is not KEY=VALUE.
    """
    from murineshiftwork.config.frozen import thaw
    from murineshiftwork.config.models import state_revision
    from murineshiftwork.session_model import StateUpdate

    bridge = config.bridge
    document = bridge.document
    if subject not in document.subjects:
        raise EntityCommandError(f"no subject {subject!r} in the config")
    known = set(bridge.packages) | set(document.tasks)
    if not task or task not in known:
        raise EntityCommandError(
            f"give a task of the config or the alias table with -t (not {task!r})"
        )
    source = bridge.loaded.state_sources.get(subject)
    if source and not source.startswith("state/"):
        raise EntityCommandError(
            f"the state of {subject!r} is in {source}, not in state/: move it to "
            f"state/{subject}.yaml first"
        )
    if not items:
        raise EntityCommandError(
            "give what to set: KEY=VALUE (a path in the task's state)"
        )
    entry = document.subjects[subject]
    state = thaw(entry.state.model_dump(mode="json")) if entry.state else {}
    current = (state.get("tasks") or {}).get(task) or {}
    now = datetime.now(UTC).astimezone()
    values: dict[tuple[str, ...], Any] = {}
    for item in items:
        key, sep, text = item.partition("=")
        path = tuple(p for p in key.strip().split(".") if p)
        if not sep or not path:
            raise EntityCommandError(f"{item}: KEY=VALUE expected (curriculum.level=3)")
        values[path] = _state_value(text)
        block: Any = current
        for part in path[:-1]:
            block = block.get(part) if isinstance(block, dict) else None
        if isinstance(block, dict) and "updated" in block and path[-1] != "updated":
            # local time without a zone, as the tasks write it
            stamp = datetime.now().isoformat(timespec="seconds")
            values.setdefault((*path[:-1], "updated"), stamp)
    basis = state_revision(state)
    updates = []
    for seq, (path, value) in enumerate(values.items()):
        before: Any = current
        for part in path:
            before = before.get(part) if isinstance(before, dict) else None
        updates.append(
            StateUpdate(
                run_id=run_id,
                seq=seq,
                at=now,
                target={"kind": "subject", "name": subject},
                path="/state/tasks/" + "/".join((task, *path)),
                op="set",
                value=value,
                basis=basis,
                before=before,
            )
        )
    return updates


def _set_state(config: Any, subject: str, task: str, items: Sequence[str]) -> Any:
    import uuid

    from murineshiftwork.output import FilesConnector

    run_id = str(uuid.uuid4())
    updates = state_updates(config, subject, task, items, run_id=run_id)
    connector = FilesConnector(
        config.root, "msw-subject-set-state", config_root=config.root
    )
    return updates, connector.apply_state(
        updates, run_id=run_id, started_at=datetime.now(UTC).astimezone()
    )


_SUBJECT_REFUSED = {
    "add": "it is msw subject new -s SUBJECT_ID [--field NAME=VALUE ...]",
    "rename": "a subject's key is its subject id, which with its fields names its "
    "data; register the new subject with msw subject new",
    "remove": "remove the subject's file from the tree (its state in state/ too); "
    "past runs keep their records",
}


def run_subject(
    subcommand: str = "",
    subject: str = "",
    task: str = "",
    values: Sequence[str] = (),
    fields: Sequence[str] = (),
    project: str = "",
    experiment: str = "",
    comment: str = "",
    filter: str = "",
    config_dir: str = "",
    files: Sequence[str] = (),
    **_: Any,
) -> None:
    """``msw subject list | show | new | set-state``."""
    if subcommand in _SUBJECT_REFUSED:
        raise EntityCommandError(
            f"msw subject {subcommand}: {_SUBJECT_REFUSED[subcommand]}"
        )
    if subcommand in ("new", "set-state") and not subject:
        raise EntityCommandError(f"give the subject: msw subject {subcommand} -s NAME")
    if subcommand == "new":
        config = _tree("subject", config_dir, files)
        path, folder = _subject_new(
            config, subject, fields, project, experiment, comment
        )
        print(f"wrote {path} (folder {folder})")
        return
    if subcommand == "set-state":
        config = _tree("subject", config_dir, files)
        subject = find_subject(config, subject)
        updates, result = _set_state(config, subject, task, values)
        for update in updates:
            print(f"{update.path} = {update.value!r} (was {update.before!r})")
        for conflict in result.conflicts:
            print(
                f"conflict at {conflict.path}: kept {conflict.kept_run}",
                file=sys.stderr,
            )
        for item in result.not_applied:
            print(f"not applied: {item.reason}", file=sys.stderr)
        print(f"{len(result.applied)} of {len(updates)} applied to {config.root}/state")
        if len(result.applied) != len(updates):
            sys.exit(1)
        return
    from murineshiftwork.config import subject_dir_of

    config = _config(config_dir, files)
    document = config.bridge.document
    loaded = config.bridge.loaded
    if subcommand == "list":
        for name in _matching(list(document.subjects), filter):
            identity = document.subjects[name].identity
            project_text = getattr(identity, "project", None) or "-"
            state = loaded.state_sources.get(name, "-")
            folder = subject_dir_of(name, identity)
            print(
                f"{name:<12} folder {folder:<28} project {project_text:<16} "
                f"state {state}  "
                f"[{_defined_at(config, 'subjects', name)}]"
            )
        return
    if subcommand == "show":
        subject = find_subject(config, subject)
        entry = document.subjects[subject].model_dump(mode="json", exclude_none=True)
        state = entry.pop("state", None)
        folder = subject_dir_of(subject, document.subjects[subject].identity)
        print(f"# {_defined_at(config, 'subjects', subject)}, folder {folder}")
        print(yaml.safe_dump({subject: entry}, sort_keys=False).rstrip())
        if state:
            from murineshiftwork.config.models import state_revision

            source = loaded.state_sources.get(subject, "?")
            print(f"# state, from {source} (revision {state_revision(state)[:12]})")
            print(yaml.safe_dump({"state": state}, sort_keys=False).rstrip())
        return
    raise EntityCommandError(f"msw subject: unknown subcommand {subcommand!r}")
