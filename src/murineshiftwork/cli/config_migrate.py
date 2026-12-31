"""``msw config migrate`` and ``msw config equivalence``: v2 to schema 3 configs.

``migrate`` reads a v2 config tree with a migration map and a key alias table (both
kept by the config repo, never by this package) and prints the plan; ``--write``
writes the schema 3 tree into an empty directory, ``--update`` regenerates an
existing one and carries its ``state/`` over (``logic/migrate/carry.py``). ``equivalence`` resolves a written
tree for every record of a v2 resolved-settings baseline and compares the two.

Both need the schema 3 config package (``murineshiftwork.config``) from msw-io.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2


def _read(path: str, what: str) -> Any:
    p = Path(path)
    if not p.is_file():
        print(f"Error: {what} {path!r} not found", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    with p.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _need_schema3() -> None:
    try:
        import murineshiftwork.config  # noqa: F401
    except ImportError:
        print(
            "Error: the schema 3 config package (murineshiftwork.config) is not "
            "installed; install an msw-io with config schema 3",
            file=sys.stderr,
        )
        sys.exit(EXIT_USAGE)


def _refuse_rules_inside(v2_dir: str, *rules: str) -> None:
    """Refuse rules kept inside the v2 tree they migrate.

    The rules live on a branch of their own, whose v2 files fall behind the branch the
    rigs commit to; migrating that checkout would carry its stale subject state.
    """
    root = Path(v2_dir).resolve()
    for rule in rules:
        if Path(rule).resolve().is_relative_to(root):
            print(
                f"Error: {rule} is inside the v2 tree {v2_dir}: migrate a checkout of "
                "the branch the rigs commit to, with the rules from another checkout",
                file=sys.stderr,
            )
            sys.exit(EXIT_USAGE)


def run_config_migrate(
    v2_dir: str = "",
    map_file: str = "",
    aliases_file: str = "",
    write: str = "",
    update: str = "",
    hosts: str = "",
    extra_subjects: list[str] | None = None,
    allow_dirty: bool = False,
    show_notes: bool = False,
    namespace: str = "msw",
    **kwargs: Any,
) -> None:
    """Handler for ``msw config migrate``."""
    _need_schema3()
    from zoneinfo import ZoneInfo

    from murineshiftwork.logic.config.io import is_schema3_tree
    from murineshiftwork.logic.migrate import carry, tree

    if write and update:
        print("Error: --write and --update exclude each other", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if update and not is_schema3_tree(update):
        print(f"Error: {update} is not a schema 3 tree (--update)", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    _refuse_rules_inside(v2_dir, map_file, aliases_file)
    map_data = _read(map_file, "migration map")
    aliases = _read(aliases_file, "alias table")
    try:
        plan = tree.plan_migration(
            Path(v2_dir),
            map_data,
            aliases,
            allow_dirty=allow_dirty,
            extra_subjects=[Path(p) for p in extra_subjects or []],
            namespace=namespace or "msw",
        )
    except (tree.MigrationError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    carried: list[str] = []
    if update and plan.ok:
        tz = map_data.get("calibration_timezone")
        carried = carry.carry_state(
            plan, carry.read_tree_state(Path(update)), ZoneInfo(tz) if tz else None
        )
    texts = tree.render(plan)
    host_texts = tree.render_hosts(plan)
    problems = (
        (tree.validate(texts) + tree.validate_hosts(host_texts)) if plan.ok else []
    )

    source = plan.source.get("revision") or "not a git checkout"
    print(f"v2 tree: {v2_dir} ({source})")
    sections: dict[str, int] = {}
    for rel in texts:
        head = rel.split("/", 1)[0]
        sections[head] = sections.get(head, 0) + 1
    print("files: " + ", ".join(f"{k} {v}" for k, v in sorted(sections.items())))
    renamed = sum(1 for name, key in plan.subjects.items() if name != key)
    print(
        f"subjects: {len(plan.subjects)}, {renamed} keyed by subject id "
        "(the v2 name is the folder name the namespace builds)"
    )
    print(f"namespace: {namespace or 'msw'} on every machine")
    if plan.copies:
        print(f"copied: {len(plan.copies)} referenced files")
    print(f"notes: {len(plan.notes)}" + ("" if show_notes else " (--notes to list)"))
    if show_notes:
        for line in plan.notes:
            print(f"  - {line}")
    for line in carried:
        print(f"  {line}" if line.startswith(("subject ", "calibration ")) else line)
    for line in plan.refusals:
        print(f"REFUSED: {line}")
    for line in problems:
        print(f"INVALID: {line}")
    target = write or update
    hosts_dir = Path(hosts or f"{target.rstrip('/').rstrip(chr(92))}.hosts")
    if plan.refusals or problems:
        print("nothing written" if target else "migration would be refused")
        sys.exit(EXIT_FINDINGS)
    if not target:
        print("dry run: nothing written (--write <dir> or --update <tree> to write)")
        return
    map_text, aliases_text = (
        Path(map_file).read_bytes(),
        Path(aliases_file).read_bytes(),
    )
    recorded, recorded_hosts = (
        tree.recorded_hashes(Path(update)) if update else ({}, {})
    )
    host_texts, kept_keys, changed_keys = tree.keep_host_keys(host_texts, hosts_dir)
    hashes = tree.file_hashes(
        texts, plan, tree.rules_files(plan, map_text, aliases_text)
    )
    rules = tree.rules_files(
        plan,
        map_text,
        aliases_text,
        files=hashes,
        hosts={rel: tree.sha256_text(t) for rel, t in host_texts.items()},
    )
    host_drift = _host_drift(hosts_dir, changed_keys, recorded_hosts)
    try:
        tree.write_hosts({}, hosts_dir, Path(target))  # refuse before writing
        if update:
            done = carry.update(Path(update), plan, texts, rules, recorded)
        else:
            written = tree.write(plan, texts, Path(write), rules)
        hosts_written = _changed_hosts(hosts_dir, host_texts)
        tree.write_hosts(host_texts, hosts_dir, Path(target))
    except tree.MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if update:
        for rel in done.drifted:
            print(
                f"warning: {rel} was edited since the last migrate; the update "
                "replaced it (put the change into the v2 files or the map)"
            )
        print(
            f"updated {update}: {len(done.written)} written, {len(done.removed)} "
            f"removed, {done.unchanged} unchanged"
        )
        for rel in done.written:
            print(f"  wrote {rel}")
        for rel in done.removed:
            print(f"  removed {rel}")
        for rel in done.kept:
            print(f"  kept {rel} (not written by migrate)")
    else:
        print(f"wrote {len(written)} files to {write}")
    for rel, keys in host_drift.items():
        print(
            f"warning: host file {hosts_dir / rel} was edited since the last "
            f"migrate; these keys take migrate's value again: {', '.join(keys)}"
        )
    for rel in hosts_written:
        print(f"  wrote {hosts_dir / rel}")
    for rel, keys in sorted(kept_keys.items()):
        print(
            f"  kept in {hosts_dir / rel} (not written by migrate): {', '.join(keys)}"
        )
    _print_hosts(plan, hosts_dir)


def _changed_hosts(hosts_dir: Path, texts: dict[str, str]) -> list[str]:
    """The host files whose content the write changes (new ones included)."""
    out = []
    for rel, text in sorted(texts.items()):
        path = hosts_dir / rel
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            out.append(rel)
    return out


def _host_drift(
    hosts_dir: Path, changed: dict[str, list[str]], recorded: dict[str, str]
) -> dict[str, list[str]]:
    """Per host file edited since the last migrate wrote it (its sha256 is not
    the recorded one, or none is recorded), the keys migrate writes whose value
    the edit changed: this write gives them migrate's value again (keys migrate
    does not write are kept)."""
    from murineshiftwork.logic.migrate.tree import sha256_text

    out = {}
    for rel, keys in sorted(changed.items()):
        path = hosts_dir / rel
        text = path.read_text(encoding="utf-8")
        if recorded.get(rel) != sha256_text(text):
            out[rel] = keys
    return out


def _print_hosts(plan: Any, hosts_dir: Path) -> None:
    """Per machine, where its host file is and what the rig must still add."""
    print(f"host files: {hosts_dir} (copy <machine>.yaml to ~/.msw-machine.yaml)")
    for name in sorted(plan.host):
        todo = plan.host_todo.get(name) or []
        print(f"  {name}: " + ("complete" if not todo else "add by hand:"))
        for line in todo:
            print(f"    - {line}")


def run_config_equivalence(
    v3_dir: str = "",
    baseline: str = "",
    map_file: str = "",
    aliases_file: str = "",
    task_dirs: list[str] | None = None,
    hosts: str = "",
    report: str = "",
    as_json: str = "",
    title: str = "Equivalence report",
    **kwargs: Any,
) -> None:
    """Handler for ``msw config equivalence``."""
    _need_schema3()
    import logging

    from murineshiftwork.logic.migrate import equivalence as eq

    map_data = _read(map_file, "migration map")
    aliases = _read(aliases_file, "alias table")
    base = Path(baseline)
    if not base.is_dir():
        print(f"Error: baseline {baseline!r} is not a directory", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if not (Path(v3_dir) / "setups").is_dir():
        print(f"Error: {v3_dir!r} is not a schema 3 tree (no setups/)", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    found = eq.find_task_dirs([Path(p) for p in task_dirs or []])
    logging.getLogger().setLevel(logging.ERROR)  # valve fit extrapolation warnings
    checker = eq.Equivalence(
        Path(v3_dir), map_data, aliases, found, host_dir=Path(hosts) if hosts else None
    )
    if checker.problems:
        for line in checker.problems:
            print(f"PACKAGE: {line}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    result = checker.run(base)
    missing = sorted(set(checker.table.tasks()) - set(found))
    extra = {
        "schema 3 tree": v3_dir,
        "baseline": baseline,
        "task packages": ", ".join(
            f"{t}" for t in sorted(found) if t in checker.table.blocks
        ),
    }
    if missing:
        extra["tasks without a package level 0"] = ", ".join(missing)
    text = eq.render_report(result, title, extra)
    if report:
        Path(report).write_text(text, encoding="utf-8")
    if as_json:
        Path(as_json).write_text(
            json.dumps(
                {
                    "records": result.records,
                    "equal": result.equal,
                    "expected": result.expected,
                    "unexpected": result.unexpected,
                    "skipped": dict(result.skipped),
                    "expected_by_id": dict(result.expected_by_id),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    compared = result.equal + result.expected + result.unexpected
    if compared == 0:
        print("Error: no baseline record could be compared", file=sys.stderr)
        sys.exit(EXIT_FINDINGS)
    print(
        f"records {result.records}, compared {compared}: equal {result.equal}, "
        f"expected {result.expected}, unexpected {result.unexpected}; "
        + ", ".join(f"skipped ({k}) {v}" for k, v in sorted(result.skipped.items()))
    )
    if not report:
        print(text)
    sys.exit(EXIT_OK if result.ok else EXIT_FINDINGS)


def _resolver(
    map_file: str,
    aliases_file: str,
    task_dirs: list[str] | None,
    hosts: str = "",
) -> Any:
    """``path -> Equivalence`` with the map, aliases and task packages read once."""
    import logging

    from murineshiftwork.logic.migrate import equivalence as eq

    map_data = _read(map_file, "migration map")
    aliases = _read(aliases_file, "alias table")
    found = eq.find_task_dirs([Path(p) for p in task_dirs or []])
    logging.getLogger().setLevel(logging.ERROR)  # valve fit extrapolation warnings

    def make(root: Path) -> Any:
        if not (Path(root) / "setups").is_dir():
            print(
                f"Error: {root!s} is not a schema 3 tree (no setups/)", file=sys.stderr
            )
            sys.exit(EXIT_USAGE)
        checker = eq.Equivalence(
            Path(root),
            map_data,
            aliases,
            found,
            host_dir=Path(hosts) if hosts else None,
        )
        if checker.problems:
            for line in checker.problems:
                print(f"PACKAGE: {line}", file=sys.stderr)
            sys.exit(EXIT_USAGE)
        return checker

    return make


def run_config_diff(
    before: str = "",
    after: str = "",
    baseline: str = "",
    map_file: str = "",
    aliases_file: str = "",
    task_dirs: list[str] | None = None,
    as_json: str = "",
    hosts: str = "",
    **kwargs: Any,
) -> None:
    """Handler for ``msw config diff``."""
    _need_schema3()
    from collections import Counter

    from murineshiftwork.logic.migrate import impact

    make = _resolver(map_file, aliases_file, task_dirs, hosts)
    diffs = impact.diff_trees(
        make(Path(before)), make(Path(after)), impact.combinations(Path(baseline))
    )
    counts = Counter(d.skipped and "skipped" or d.diff.status for d in diffs)
    moved = [d for d in diffs if d.diff is not None and d.diff.status != "same"]
    moved = [d for d in moved if d.diff.status != "refused"]
    for d in moved:
        where = " ".join(f"{k}={d.combo.get(k)}" for k in impact.COMBO_KEYS)
        print(f"{d.diff.status}: {where}")
        for c in d.diff.changes:
            print(f"  {c.pointer}: {c.before!r} -> {c.after!r}")
        if d.diff.error:
            print(f"  {d.diff.error}")
    print(", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if as_json:
        Path(as_json).write_text(
            json.dumps(
                [
                    {
                        **d.combo,
                        "status": d.diff.status,
                        "error": d.diff.error,
                        "changes": [
                            {"pointer": c.pointer, "before": c.before, "after": c.after}
                            for c in d.diff.changes
                        ],
                    }
                    for d in moved
                ],
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
    sys.exit(EXIT_FINDINGS if moved else EXIT_OK)


def run_config_edits(
    tree: str = "",
    edits_file: str = "",
    baseline: str = "",
    map_file: str = "",
    aliases_file: str = "",
    task_dirs: list[str] | None = None,
    every: bool = False,
    hosts: str = "",
    **kwargs: Any,
) -> None:
    """Handler for ``msw config edits``."""
    _need_schema3()
    from murineshiftwork.logic.migrate import impact

    edits = _read(edits_file, "edit list")
    if not isinstance(edits, list) or not edits:
        print(f"Error: {edits_file!r} holds no list of edits", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    make = _resolver(map_file, aliases_file, task_dirs, hosts)
    results = impact.check_edits(
        Path(tree), edits, impact.combinations(Path(baseline)), make, every=every
    )
    for r in results:
        print(f"{'ok  ' if r.ok else 'FAIL'} {r.name}: {r.changed} runs changed")
        for problem in r.problems[:20]:
            print(f"     {problem}")
        if len(r.problems) > 20:
            print(f"     ... {len(r.problems) - 20} more")
    failed = sum(not r.ok for r in results)
    print(f"{len(results) - failed} of {len(results)} edits as expected")
    sys.exit(EXIT_FINDINGS if failed else EXIT_OK)
