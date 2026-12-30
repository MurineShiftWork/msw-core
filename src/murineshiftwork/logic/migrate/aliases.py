"""The key alias table: v2 flat task-settings keys to schema 3 paths, with conversions.

A v2 key is a dotted leaf path of the flat task settings (``trial.rewards_ul``); a list
or a mapping set as a whole is one key. Each entry has a ``status``:

- ``moved``: same value at ``to``;
- ``renamed``: new path ``to``, and ``convert`` names the conversion when the value
  changes shape or unit;
- ``derived-at-bind``: no config leaf; bind computes it from the entities the setup
  uses or the host file, and ``bind`` says how the v2 value is rebuilt;
- ``dropped``: not carried.

A ``moved`` or ``renamed`` entry may also hold ``bind`` (the rule that gives the
value when no level sets it) and ``levels: modes`` (carried from a mode or preset
block only; at a default level the value is left to the bind rule).

Lookup precedence per task, lowest first: ``common``, the task's ``moved``,
``moved_unread`` and ``procedure_moved`` lists, the task's ``keys``. Patterns apply only
to keys nothing else names.

Every conversion has an exact inverse, so a v3 value read back gives the v2 value.
"""

from __future__ import annotations

import copy
import fnmatch
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

UL = "ul"


def _scale(factor: float) -> Callable[[Any], Any]:
    def apply(value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, list):
            return [apply(v) for v in value]
        if isinstance(value, int | float):
            return value * factor
        raise ValueError(f"cannot convert {value!r}: not a number")

    return apply


def _amount(value: Any) -> Any:
    return {"amount": value, "unit": UL}


def _amount_back(value: Any) -> Any:
    if isinstance(value, Mapping) and "amount" in value:
        return value["amount"]
    return value


def _amounts(value: Any) -> Any:
    return {"unit": UL, "amounts": value}


def _amounts_back(value: Any) -> Any:
    if isinstance(value, Mapping) and "amounts" in value:
        return value["amounts"]
    return value


def _items(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    out = []
    for item in value:
        if isinstance(item, Mapping):
            item = {("amount" if k == "amount_ul" else k): v for k, v in item.items()}
        out.append(item)
    return out


def _items_back(value: Any) -> Any:
    if not isinstance(value, list):
        return value
    out = []
    for item in value:
        if isinstance(item, Mapping):
            item = {("amount_ul" if k == "amount" else k): v for k, v in item.items()}
        out.append(item)
    return out


def _distribution(value: Any) -> Any:
    if not isinstance(value, Mapping):
        return value
    return {"unit": UL, "by_position": {k: _items(v) for k, v in value.items()}}


def _distribution_back(value: Any) -> Any:
    if not isinstance(value, Mapping) or "by_position" not in value:
        return value
    return {k: _items_back(v) for k, v in (value["by_position"] or {}).items()}


def _sound_kind(value: Any) -> Any:
    if value == -1:
        return {"kind": "noise"}
    return {"kind": "tone", "frequency_hz": value}


def _sound_kind_back(value: Any) -> Any:
    if not isinstance(value, Mapping):
        return value
    if value.get("kind") == "noise":
        return -1
    return value.get("frequency_hz")


@dataclass(frozen=True)
class Conversion:
    """A value conversion and its inverse.

    ``merge`` conversions write several keys into the mapping at ``to`` (the sound
    ``kind`` switch sits next to ``amplitude``) instead of replacing it.
    """

    forward: Callable[[Any], Any]
    inverse: Callable[[Any], Any]
    merge: bool = False


CONVERSIONS: dict[str, Conversion] = {
    "ms_to_s": Conversion(_scale(1e-3), _scale(1e3)),
    "min_to_s": Conversion(_scale(60.0), _scale(1 / 60.0)),
    "percent_to_fraction": Conversion(_scale(1e-2), _scale(1e2)),
    "amount_ul": Conversion(_amount, _amount_back),
    "amounts_ul": Conversion(_amounts, _amounts_back),
    "distribution_ul": Conversion(_distribution, _distribution_back),
    "items_amount_ul": Conversion(_items, _items_back),
    "sound_kind": Conversion(_sound_kind, _sound_kind_back, merge=True),
}
"""The conversions an alias entry may name, by name."""

STATUSES = ("moved", "renamed", "derived-at-bind", "dropped")


@dataclass(frozen=True)
class Alias:
    """One resolved alias entry for a (task, v2 key)."""

    key: str
    status: str
    to: str | None = None
    convert: str | None = None
    bind: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def conversion(self) -> Conversion | None:
        return CONVERSIONS[self.convert] if self.convert else None

    def to_v3(self, value: Any) -> Any:
        """Return ``value`` in its schema 3 form."""
        conv = self.conversion
        return conv.forward(copy.deepcopy(value)) if conv else copy.deepcopy(value)

    def to_v2(self, value: Any) -> Any:
        """Return a schema 3 value in its v2 form."""
        conv = self.conversion
        return conv.inverse(copy.deepcopy(value)) if conv else copy.deepcopy(value)


class AliasError(ValueError):
    """The alias table is malformed or does not cover a key."""


class AliasTable:
    """The alias table, indexed per task.

    Args:
        data: the parsed alias file (``common`` and ``tasks``).
    """

    def __init__(self, data: Mapping[str, Any]):
        self.common: dict[str, Any] = dict(data.get("common") or {})
        self.blocks: dict[str, Any] = {
            t: dict(b or {}) for t, b in (data.get("tasks") or {}).items()
        }
        self._index: dict[str, dict[str, Alias]] = {}
        self._patterns: dict[str, dict[str, Mapping[str, Any]]] = {}
        for task, block in self.blocks.items():
            index: dict[str, Alias] = {}
            for key, entry in self.common.items():
                index[key] = self._alias(task, key, entry)
            for key in block.get("moved") or []:
                index[key] = Alias(key, "moved", f"settings.tasks.{task}.{key}")
            for key in block.get("moved_unread") or []:
                index[key] = Alias(key, "moved", f"settings.tasks.{task}.{key}")
            proc = block.get("procedure", task)
            for key in block.get("procedure_moved") or []:
                index[key] = Alias(key, "moved", f"procedures.{proc}.settings.{key}")
            for key, entry in (block.get("keys") or {}).items():
                index[key] = self._alias(task, key, entry)
            self._index[task] = index
            self._patterns[task] = dict(block.get("patterns") or {})

    @staticmethod
    def _alias(task: str, key: str, entry: Mapping[str, Any]) -> Alias:
        status = entry.get("status")
        if status not in STATUSES:
            raise AliasError(
                f"{task}: {key}: status {status!r} is not one of {STATUSES}"
            )
        convert = entry.get("convert")
        if convert is not None and convert not in CONVERSIONS:
            raise AliasError(f"{task}: {key}: unknown conversion {convert!r}")
        to = entry.get("to")
        if to is not None:
            to = str(to).format(key=key, task=task)
        if status in ("moved", "renamed") and not to:
            raise AliasError(f"{task}: {key}: {status} needs `to`")
        return Alias(
            key=key,
            status=status,
            to=to,
            convert=convert,
            bind=dict(entry.get("bind") or {}),
            raw=dict(entry),
        )

    def tasks(self) -> list[str]:
        """Return the task names the table has a block for."""
        return sorted(self.blocks)

    def procedure(self, task: str) -> str | None:
        """Return the procedure a v2 task becomes, or ``None`` for a task."""
        block = self.blocks.get(task) or {}
        return block.get("procedure")

    def lookup(self, task: str, key: str) -> Alias | None:
        """Return the entry for exactly ``key`` of ``task``, or ``None``."""
        index = self._index.get(task)
        if index is None:
            return None
        if key in index:
            return index[key]
        for pattern, entry in self._patterns[task].items():
            if fnmatch.fnmatchcase(key, pattern):
                return self._alias(task, key, entry)
        return None

    def lookup_prefix(self, task: str, key: str) -> tuple[Alias, str] | None:
        """Return the entry of ``key`` or of its longest named parent, and the rest.

        A key below a mapping the table names as a whole (``curriculum.sequences.x``
        below ``curriculum.sequences``) is found through its parent; the rest is the
        dotted path below it (``"x"``), or ``""`` for an exact hit.
        """
        parts = key.split(".")
        for n in range(len(parts), 0, -1):
            alias = self.lookup(task, ".".join(parts[:n]))
            if alias is not None:
                return alias, ".".join(parts[n:])
        return None

    def has_deeper(self, task: str, key: str) -> bool:
        """Return whether the table names a key below ``key`` for ``task``."""
        prefix = key + "."
        if any(k.startswith(prefix) for k in self._index.get(task, {})):
            return True
        depth = key.count(".") + 1
        for pattern in self._patterns.get(task, {}):
            parts = pattern.split(".")
            if len(parts) > depth and fnmatch.fnmatchcase(key, ".".join(parts[:depth])):
                return True
        return False

    def own(self, task: str, key: str) -> bool:
        """Whether ``task``'s own block names ``key`` (not only the common entries)."""
        block = self.blocks.get(task) or {}
        return key in (block.get("keys") or {}) or any(
            key in (block.get(name) or [])
            for name in ("moved", "moved_unread", "procedure_moved")
        )

    def entries(self, task: str) -> dict[str, Alias]:
        """Return every explicitly named entry of ``task`` (patterns excluded)."""
        return dict(self._index.get(task, {}))
