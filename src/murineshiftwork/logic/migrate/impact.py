"""What an edit to a schema 3 tree changes, over every combination that has run.

The combinations are those of a resolved-settings baseline (the runs the rigs have
made); each is resolved on both trees through :class:`Equivalence`, so the task
packages' level 0 and modes take part as on a rig, and compared leaf by leaf
(:func:`murineshiftwork.config.introspect.diff_runs`).

**Edit checks.** An edit file lists edits with the reach each is meant to have::

    - name: a shorter barcode bit on one setup
      file: setups/setup-x.yaml
      key: setups.setup-x.settings.barcode.bit_duration_s   # dotted, into the file
      value: 0.05            # or: inherit: true, or: delete: true
      expect:
        runs: [{setup: setup-x}]           # every run that changes matches one
        leaves: [/settings/barcode]        # every changed leaf starts with one
        status: [changed]                  # allowed statuses (default: changed)
        min_runs: 1                        # it must change something (default 1)

Each edit is applied alone to a copy of the tree. It passes when every run that
does not match ``runs`` is the same, the runs that changed have only the allowed
statuses and leaves, and at least ``min_runs`` runs changed.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from murineshiftwork.logic.migrate.equivalence import Equivalence, iter_records

RUN_ID = "00000000-0000-4000-8000-00000000d1ff"
"""One run id for both sides, so runs differ only where the trees do."""

COMBO_KEYS = ("setup", "subject", "task", "mode")


def combinations(baseline: Path) -> list[dict[str, Any]]:
    """The distinct (setup, subject, task, mode) of a baseline, in a stable order."""
    seen: dict[tuple, dict[str, Any]] = {}
    for _, record in iter_records(baseline):
        combo = record["combination"]
        key = tuple(combo.get(k) or "" for k in COMBO_KEYS)
        seen.setdefault(key, {k: combo.get(k) for k in COMBO_KEYS})
    return [seen[k] for k in sorted(seen)]


@dataclass
class ComboDiff:
    """One combination's :class:`RunDiff` (``diff``), or why it was skipped."""

    combo: dict[str, Any]
    diff: Any = None
    skipped: str = ""


def representative(combos: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A subset with every (setup, task, mode) and every (subject, task) at least once.

    An edit that changes runs through any entity changes at least one of these, so
    checking that the rest stay the same over this subset finds an edit's stray
    reach at a fraction of the cost of every combination.
    """
    seen: set[tuple] = set()
    out = []
    for combo in combos:
        keys = {
            ("stm", combo["setup"], combo["task"], combo.get("mode") or ""),
            ("sub", combo["subject"], combo["task"]),
        }
        if keys - seen:
            seen |= keys
            out.append(dict(combo))
    return out


def _key(combo: Mapping[str, Any]) -> tuple:
    return tuple(combo.get(k) or "" for k in COMBO_KEYS)


class Resolved:
    """Runs of one tree by combination.

    ``keep``: every run is kept for the next call (``msw config edits`` compares
    the unedited tree with each edit), without its provenance, which a
    comparison does not read and which is most of a run's memory. Otherwise only
    the last run is kept: a diff resolves each combination once per tree, and a
    tree of every baseline combination does not fit in memory.
    """

    def __init__(self, tree: Equivalence, keep: bool = True) -> None:
        self.tree = tree
        self.keep = keep
        self._runs: dict[tuple, Any] = {}

    def __call__(self, combo: Mapping[str, Any]) -> Any:
        from murineshiftwork.config import ConfigError

        key = _key(combo)
        if key not in self._runs:
            if not self.keep:
                self._runs.clear()
            try:
                run = self.tree.resolve_combo(combo, RUN_ID)
                self._runs[key] = run.model_copy(update={"provenance": {}})
            except ConfigError as exc:
                self._runs[key] = exc
        found = self._runs[key]
        if isinstance(found, Exception):
            raise found
        return found

    def refusal(self, combo: Mapping[str, Any]) -> str:
        """The refusal of ``combo`` on this tree, or ``""`` when it resolves."""
        from murineshiftwork.config import ConfigError

        try:
            self(combo)
        except ConfigError as exc:
            return str(exc)
        return ""


def diff_trees(
    before: Equivalence | Resolved,
    after: Equivalence | Resolved,
    combos: Iterable[Mapping[str, Any]],
) -> list[ComboDiff]:
    """Resolve every combination on both trees and compare the runs.

    A combination one tree cannot hold (its setup or subject removed, a task
    dropped from the alias table) differs like a refusal: ``now-refused`` when
    the edit removed it, ``now-resolves`` when it added it; skipped only when
    neither tree holds it. A run refused on both sides for a different reason
    is ``changed``, with both reasons.
    """
    from murineshiftwork.config.introspect import RunDiff, diff_runs

    first = before if isinstance(before, Resolved) else Resolved(before, keep=False)
    second = after if isinstance(after, Resolved) else Resolved(after, keep=False)
    out = []
    for combo in combos:
        why_before = first.tree.skip_reason(combo)
        why_after = second.tree.skip_reason(combo)
        if why_before and why_after:
            out.append(ComboDiff(dict(combo), skipped=why_after))
            continue
        name = " ".join(f"{k}={combo.get(k)}" for k in COMBO_KEYS)
        if why_after:
            gone = RunDiff(name, "now-refused", error=f"after: {why_after}")
            out.append(ComboDiff(dict(combo), gone))
            continue
        if why_before:
            new = RunDiff(name, "now-resolves", error=f"before: {why_before}")
            out.append(ComboDiff(dict(combo), new))
            continue
        request = first.tree.request(combo, RUN_ID)
        [diff] = diff_runs(
            [request],
            lambda _r, c=combo: first(c),
            lambda _r, c=combo: second(c),
        )
        if diff.status == "refused":
            reasons = (first.refusal(combo), second.refusal(combo))
            if reasons[0] != reasons[1]:
                diff = RunDiff(
                    diff.request,
                    "changed",
                    error=f"refused for another reason: {reasons[0]} -> {reasons[1]}",
                )
        out.append(ComboDiff(dict(combo), diff))
    return out


# --- edits --------------------------------------------------------------------------


@dataclass
class EditResult:
    """The outcome of one edit check."""

    name: str
    changed: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def apply_edit(root: Path, edit: Mapping[str, Any]) -> None:
    """Apply one edit to the tree at ``root`` in place."""
    import yaml
    from murineshiftwork.config.merge import INHERIT

    path = root / edit["file"]
    text = path.read_text(encoding="utf-8") if path.exists() else "schema_version: 3\n"
    body = text.split("---\n", 1)[1] if "---\n" in text else text
    data = yaml.safe_load(body) or {}
    keys = str(edit["key"]).split(".")
    node: Any = data
    for key in keys[:-1]:
        node = _child(node, key)
    last: Any = _key_in(node, keys[-1])
    if edit.get("delete"):
        node.pop(last, None) if isinstance(node, dict) else node.pop(last)
    elif edit.get("inherit"):
        node[last] = INHERIT
    else:
        node[last] = edit["value"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _key_in(node: Any, key: str) -> Any:
    """``key`` as the node holds it: a list index, an integer key (valves, ports)."""
    if isinstance(node, list):
        return int(key)
    if key not in node and key.lstrip("-").isdigit() and int(key) in node:
        return int(key)
    return key


def _child(node: Any, key: str) -> Any:
    k = _key_in(node, key)
    if isinstance(node, list):
        return node[k]
    if not isinstance(node.get(k), dict | list):
        node[k] = {}
    return node[k]


def _matches(combo: Mapping[str, Any], selectors: list[Mapping[str, Any]]) -> bool:
    return any(
        all((combo.get(k) or None) == (v or None) for k, v in sel.items())
        for sel in selectors
    )


def judge(edit: Mapping[str, Any], diffs: list[ComboDiff]) -> EditResult:
    """Compare an edit's diffs with what it expects."""
    expect = edit.get("expect") or {}
    selectors = list(expect.get("runs") or [])
    leaves = tuple(expect.get("leaves") or ())
    statuses = set(expect.get("status") or ["changed"])
    result = EditResult(str(edit.get("name") or edit["key"]))
    for item in diffs:
        if item.diff is None or item.diff.status in ("same", "refused"):
            continue
        result.changed += 1
        where = ", ".join(f"{k}={item.combo.get(k)}" for k in COMBO_KEYS)
        if not _matches(item.combo, selectors):
            result.problems.append(
                f"{where}: changed ({item.diff.status}), not expected"
            )
            continue
        if item.diff.status not in statuses:
            result.problems.append(
                f"{where}: {item.diff.status}, expected {sorted(statuses)}: "
                f"{item.diff.error}"
            )
            continue
        for change in item.diff.changes:
            if leaves and not change.pointer.startswith(leaves):
                result.problems.append(
                    f"{where}: {change.pointer} changed "
                    f"({change.before!r} -> {change.after!r}), not an expected leaf"
                )
    if result.changed < int(expect.get("min_runs", 1)):
        result.problems.append(
            f"changed {result.changed} runs, expected at least {expect.get('min_runs', 1)}"
        )
    return result


def check_edits(
    root: Path,
    edits: list[Mapping[str, Any]],
    combos: list[Mapping[str, Any]],
    make: Any,
    every: bool = False,
) -> list[EditResult]:
    """Apply each edit alone to a copy of ``root`` and judge its reach.

    ``make(path) -> Equivalence`` builds the resolver for a tree. Each edit is
    compared over the combinations its ``expect.runs`` names and, unless
    ``every`` is set, a :func:`representative` subset of the others.
    """
    before = Resolved(make(root))
    usable = [c for c in combos if not before.tree.skip_reason(c)]
    sample = usable if every else representative(usable)
    results = []
    for edit in edits:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "tree"
            shutil.copytree(root, copy)
            apply_edit(copy, edit)
            try:
                after = make(copy)
            except Exception as exc:  # noqa: BLE001 - a refused tree is an outcome
                result = EditResult(str(edit.get("name") or edit["key"]))
                if "load-refused" not in (edit.get("expect") or {}).get("status", []):
                    result.problems.append(f"the edited tree does not load: {exc}")
                results.append(result)
                continue
            selectors = list((edit.get("expect") or {}).get("runs") or [])
            named = [c for c in usable if _matches(c, selectors)]
            chosen = {_key(c): c for c in [*named, *sample]}
            results.append(judge(edit, diff_trees(before, after, chosen.values())))
    return results
