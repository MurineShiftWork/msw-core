"""Regenerate a migrated tree in place, keeping the state its runs wrote.

``msw config migrate V2 --update TREE`` rebuilds every generated fragment of an
existing schema 3 tree from the v2 files and the rules, and carries the tree's
``state/`` over: subject state and valve calibrations that runs on the rigs wrote
after the last migration. Both sides may have moved since (rigs still on v2 commit
subject state to the v2 branch), so the newer state wins, decided per piece:

- **Subject state:** per task block (``state.tasks.<t>``), by the newest timestamp it
  holds (``updated``, ``updated_at``, ``measured_at``). The v2 block wins only when both
  carry a timestamp and the v2 one is later, or the tree has no block for the task;
  anything else under ``state`` is the tree's.
- **Valve calibrations:** per valve, by ``measured_at``; on a tie the tree's. The tree's
  calibration is the one a run would load: ``state/machines.<m>.yaml`` over a
  calibration an older migration left in ``machines/<m>.yaml``.
- **Inferred substances:** a v2 calibration records no substance, so migrate labels it
  with its port's reward substance and marks it ``provenance.source: migrated``. A kept
  calibration with that mark takes the substance the map's port line names now
  (a map that corrects the reward substance relabels it). A calibration a run
  measured (``source: procedure``, the substance it ran with) or one entered by hand
  (``manual``) keeps its substance.

State a tree holds under a subject's v2 name (a tree migrated before subjects were
keyed by subject id) moves to the subject's key, ``state/<subject_id>.yaml``, with
its content unchanged; the old file is removed.

Naive v2 timestamps are read in the map's ``calibration_timezone``. A tree subject no
v2 subject file defines keeps its state (the loader ignores it until a file defines
the subject); a calibration of a valve the map no longer has is dropped, with a line.
Every choice is reported.

Writing touches only what changes: a file whose content is already what the update
would write is left as is, so the tree's history shows real changes only. A generated
file the new plan no longer holds is removed, as are host files an older migration
wrote into the tree (they are written outside it now); a hand-written fragment (no migrate
header) in a section directory refuses the update, since regenerating would lose it.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from murineshiftwork.logic.migrate.tree import (
    GENERATED,
    GITIGNORE,
    SCHEMA_VERSION,
    SECTION_DIRS,
    MigrationError,
    Plan,
)

STATE = "state"
TIME_KEYS = frozenset({"updated", "updated_at", "measured_at"})
"""Keys whose value dates a piece of state."""


@dataclass
class TreeState:
    """The state an existing tree holds, with the file each piece came from."""

    subjects: dict[str, tuple[dict[str, Any], str]] = field(default_factory=dict)
    calibrations: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = field(
        default_factory=dict
    )


def _body(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def read_tree_state(root: Path) -> TreeState:
    """Read the subject state and valve calibrations of a schema 3 tree."""
    out = TreeState()
    for path in sorted((root / "machines").glob("*.yaml")):
        _calibrations(out, _body(path), path.relative_to(root).as_posix())
    for path in sorted((root / STATE).glob("*.yaml")):
        rel = path.relative_to(root).as_posix()
        body = _body(path)
        for name, entry in (body.get("subjects") or {}).items():
            if isinstance(entry, Mapping) and "state" in entry:
                out.subjects[str(name)] = (copy.deepcopy(dict(entry["state"])), rel)
        _calibrations(out, body, rel)
    return out


def _calibrations(out: TreeState, body: Mapping, rel: str) -> None:
    for m_name, machine in (body.get("machines") or {}).items():
        for b_name, box in ((machine or {}).get("boxes") or {}).items():
            for number, valve in ((box or {}).get("valves") or {}).items():
                cal = (valve or {}).get("calibration")
                if cal:
                    key = (str(m_name), str(b_name), str(number))
                    out.calibrations[key] = (copy.deepcopy(dict(cal)), rel)


def _moment(value: Any, tz: ZoneInfo | None) -> datetime | None:
    try:
        moment = (
            value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        )
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz) if tz else moment
    elif tz is None:
        moment = moment.replace(tzinfo=None)
    return moment


def newest(block: Any, tz: ZoneInfo | None) -> datetime | None:
    """The latest timestamp a piece of state holds (:data:`TIME_KEYS`), or ``None``."""
    found = [m for m in _times(block, tz) if m is not None]
    try:
        return max(found) if found else None
    except TypeError:  # naive against aware: no zone to compare them in
        return None


def _times(block: Any, tz: ZoneInfo | None) -> Iterator[datetime | None]:
    if isinstance(block, Mapping):
        for key, value in block.items():
            if key in TIME_KEYS and not isinstance(value, Mapping | list):
                yield _moment(value, tz)
            else:
                yield from _times(value, tz)
    elif isinstance(block, list):
        for item in block:
            yield from _times(item, tz)


def _later(a: datetime | None, b: datetime | None) -> bool:
    """Whether ``a`` is strictly later than ``b`` (both known and comparable)."""
    if a is None or b is None:
        return False
    try:
        return a > b
    except TypeError:
        return False


def carry_state(plan: Plan, tree: TreeState, tz: ZoneInfo | None) -> list[str]:
    """Merge the tree's state into the plan's ``state/`` files; return what was chosen.

    The plan's state comes from v2; after this each ``state/<s>.yaml`` and
    ``state/machines.<m>.yaml`` holds the newer of the two per piece.
    """
    lines: list[str] = []
    files = plan.files
    # a tree migrated before subjects were keyed by subject id holds their state
    # under the v2 name: it moves to the key, content unchanged
    for old, key in sorted(plan.subjects.items()):
        if old != key and old in tree.subjects and key not in tree.subjects:
            state, rel = tree.subjects.pop(old)
            tree.subjects[key] = (state, rel)
            lines.append(
                f"subject {key}: state of {old} from {rel} moved to {STATE}/{key}.yaml"
            )
    v2_subjects = {
        name: entry["state"]
        for rel, doc in files.items()
        if rel.startswith(f"{STATE}/") and not rel.startswith(f"{STATE}/machines.")
        for name, entry in (doc.get("subjects") or {}).items()
    }
    defined = {
        name
        for rel, doc in files.items()
        if rel.startswith("subjects/")
        for name in doc.get("subjects") or {}
    }
    kept = newer_v2 = 0
    for name in sorted(set(v2_subjects) | set(tree.subjects)):
        v2_state = copy.deepcopy(v2_subjects.get(name) or {})
        if name not in tree.subjects:
            lines.append(f"subject {name}: no state in the tree; v2 state")
            continue
        state, rel = tree.subjects[name]
        merged = copy.deepcopy(state)
        tasks = merged.setdefault("tasks", {}) if v2_state.get("tasks") else None
        for task, block in sorted((v2_state.get("tasks") or {}).items()):
            ours = (tasks or {}).get(task)
            if ours is None:
                tasks[task] = block  # type: ignore[index]
                lines.append(f"subject {name}: {task}: only in v2; v2 state")
                newer_v2 += 1
                continue
            t_v2, t_tree = newest(block, tz), newest(ours, tz)
            if ours == block:
                continue
            if _later(t_v2, t_tree):
                tasks[task] = block  # type: ignore[index]
                lines.append(
                    f"subject {name}: {task}: v2 newer ({_iso(t_v2)} over the tree's "
                    f"{_iso(t_tree)}); v2 state"
                )
                newer_v2 += 1
            else:
                lines.append(
                    f"subject {name}: {task}: tree kept ({_iso(t_tree)}; v2 "
                    f"{_iso(t_v2)}, from {rel})"
                )
                kept += 1
        if name not in defined:
            lines.append(
                f"subject {name}: state kept from {rel}; no v2 subject file defines it"
            )
        files[f"{STATE}/{name}.yaml"] = {
            "schema_version": SCHEMA_VERSION,
            "subjects": {name: {"state": merged}},
        }
    lines += _carry_calibrations(plan, tree, tz)
    lines.insert(
        0,
        f"state carried: {len(tree.subjects)} subjects from the tree "
        f"({kept} task blocks kept over v2, {newer_v2} taken from v2), "
        f"{len(tree.calibrations)} valve calibrations",
    )
    return lines


def _carry_calibrations(plan: Plan, tree: TreeState, tz: ZoneInfo | None) -> list[str]:
    lines: list[str] = []
    files = plan.files
    declared: set[tuple[str, str, str]] = set()
    substances: dict[tuple[str, str, str], str] = {}
    for rel, doc in files.items():
        if rel.startswith("machines/"):
            for m_name, machine in (doc.get("machines") or {}).items():
                for b_name, box in (machine.get("boxes") or {}).items():
                    for number in box.get("valves") or {}:
                        declared.add((m_name, b_name, str(number)))
                    for number, port in (box.get("ports") or {}).items():
                        reward = (port or {}).get("reward") or {}
                        if reward.get("substance"):
                            valve_key = (m_name, b_name, str(number))
                            substances[valve_key] = reward["substance"]
    for (m_name, b_name, number), (cal, rel) in sorted(tree.calibrations.items()):
        where = f"{m_name}/{b_name} valve {number}"
        if (m_name, b_name, number) not in declared:
            lines.append(
                f"calibration {where} ({rel}): dropped, the map has no such valve"
            )
            continue
        fragment = files.setdefault(
            f"{STATE}/machines.{m_name}.yaml",
            {"schema_version": SCHEMA_VERSION, "machines": {m_name: {"boxes": {}}}},
        )
        valves = (
            fragment["machines"][m_name]["boxes"]
            .setdefault(b_name, {"valves": {}})
            .setdefault("valves", {})
        )
        key = int(number) if number.isdigit() else number
        ours = (valves.get(key) or {}).get("calibration")
        t_tree = _moment(cal.get("measured_at"), tz)
        t_v2 = _moment((ours or {}).get("measured_at"), tz)
        if ours is not None and _later(t_v2, t_tree):
            lines.append(
                f"calibration {where}: v2 newer ({_iso(t_v2)} over {_iso(t_tree)})"
            )
            continue
        line = substances.get((m_name, b_name, number))
        if (
            line
            and (cal.get("provenance") or {}).get("source") == "migrated"
            and cal.get("substance") != line
        ):
            lines.append(
                f"calibration {where}: substance {cal.get('substance')!r} relabelled "
                f"{line!r} (inferred by migrate from the port line)"
            )
            cal = {**cal, "substance": line}
        if ours != cal:
            lines.append(f"calibration {where}: tree kept ({_iso(t_tree)}, {rel})")
        valves[key] = {"calibration": cal}
    return lines


def _iso(moment: datetime | None) -> str:
    return moment.isoformat() if moment else "no date"


@dataclass
class Update:
    """What ``--update`` did to a tree."""

    written: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: int = 0
    kept: list[str] = field(default_factory=list)
    """Files under ``state/`` migrate neither wrote nor took state from: left as
    they are."""
    drifted: list[str] = field(default_factory=list)
    """Files whose content is not what the last migrate wrote (a hand edit) and
    that this update replaces."""


def is_generated(path: Path) -> bool:
    """Whether a tree file was written by migrate (its first line says so)."""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return f.readline().startswith(GENERATED)
    except OSError:
        return False


def hand_written(root: Path, texts: Mapping[str, str]) -> list[str]:
    """Fragments in the tree's section directories migrate did not write and would
    not write again: regenerating the tree would lose them."""
    out = []
    for head in SECTION_DIRS:
        for path in sorted((root / head).rglob("*.yaml")):
            rel = path.relative_to(root).as_posix()
            if rel not in texts and not is_generated(path):
                out.append(rel)
    return out


def update(
    root: Path,
    plan: Plan,
    texts: Mapping[str, str],
    extra: Mapping[str, bytes],
    recorded: Mapping[str, str] | None = None,
) -> Update:
    """Write a regenerated plan over an existing tree (see the module doc).

    ``recorded`` is the sha256 per file the last migrate wrote (``.msw/migrate.
    yaml`` ``files``): a file that no longer has it and that the update replaces is
    listed as drifted. A file under ``state/`` is removed only when migrate wrote it
    or took state from it; any other is kept and listed.

    Raises:
        MigrationError: the tree holds hand-written fragments.
    """
    import hashlib

    lost = hand_written(root, texts)
    if lost:
        raise MigrationError(
            f"{root}: not written by migrate, an update would remove them: "
            f"{', '.join(lost)}; move them into the v2 files or the map first"
        )
    out = Update()
    wanted: dict[str, bytes] = {rel: t.encode("utf-8") for rel, t in texts.items()}
    wanted.update(extra)
    wanted[".gitignore"] = GITIGNORE.encode("utf-8")
    for rel, src in plan.copies.items():
        wanted[rel] = Path(src).read_bytes()
    state = read_tree_state(root)
    carried = {rel for _, rel in state.subjects.values()} | {
        rel for _, rel in state.calibrations.values()
    }
    for rel, sha in sorted((recorded or {}).items()):
        path = root / rel
        if not path.is_file() or rel not in wanted:
            continue
        current = path.read_bytes()
        if hashlib.sha256(current).hexdigest() != sha and current != wanted[rel]:
            out.drifted.append(rel)
    for path in _tree_files(root):
        rel = path.relative_to(root).as_posix()
        if rel in wanted:
            continue
        top = rel.split("/", 1)[0]
        if top == STATE and not (rel in carried or is_generated(path)):
            out.kept.append(rel)  # hand-written: neither migrate's nor state it read
            continue
        if (
            # a state file whose content went to the per-subject or per-machine file
            (top == STATE and path.suffix == ".yaml")
            # host files: per host, written outside the tree now
            or (top == "host" and path.suffix == ".yaml")
            or is_generated(path)
        ):
            path.unlink()
            out.removed.append(rel)
    for rel, data in sorted(wanted.items()):
        path = root / rel
        if path.is_file() and _same_content(rel, path.read_bytes(), data):
            out.unchanged += 1
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        out.written.append(rel)
    return out


def _tree_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if path.is_file() and rel.parts[0] != ".git" and rel.name != ".lock":
            yield path


def _same_content(rel: str, old: bytes, new: bytes) -> bool:
    """Equal bytes, or for a state file the same data (runs write their own header
    and layout; rewriting only that would be noise in the tree's history)."""
    if old == new:
        return True
    if not rel.startswith(f"{STATE}/"):
        return False
    try:
        a, b = yaml.safe_load(old) or {}, yaml.safe_load(new) or {}
    except yaml.YAMLError:
        return False
    return bool(_plain(a) == _plain(b))


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value
