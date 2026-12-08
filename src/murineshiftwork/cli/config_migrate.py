"""``msw config migrate`` and ``msw config equivalence``: v2 to schema 3 configs.

``migrate`` reads a v2 config tree with a migration map and a key alias table (both
kept by the config repo, never by this package) and prints the plan; ``--write``
writes the schema 3 tree into an empty directory. ``equivalence`` resolves a written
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


def run_config_migrate(
    v2_dir: str = "",
    map_file: str = "",
    aliases_file: str = "",
    write: str = "",
    extra_subjects: list[str] | None = None,
    allow_dirty: bool = False,
    show_notes: bool = False,
    **kwargs: Any,
) -> None:
    """Handler for ``msw config migrate``."""
    _need_schema3()
    from murineshiftwork.logic.migrate import tree

    map_data = _read(map_file, "migration map")
    aliases = _read(aliases_file, "alias table")
    try:
        plan = tree.plan_migration(
            Path(v2_dir),
            map_data,
            aliases,
            allow_dirty=allow_dirty,
            extra_subjects=[Path(p) for p in extra_subjects or []],
        )
    except (tree.MigrationError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    texts = tree.render(plan)
    problems = tree.validate(texts) if plan.ok else []

    source = plan.source.get("revision") or "not a git checkout"
    print(f"v2 tree: {v2_dir} ({source})")
    sections: dict[str, int] = {}
    for rel in texts:
        head = rel.split("/", 1)[0]
        sections[head] = sections.get(head, 0) + 1
    print("files: " + ", ".join(f"{k} {v}" for k, v in sorted(sections.items())))
    if plan.copies:
        print(f"copied: {len(plan.copies)} referenced files")
    print(f"notes: {len(plan.notes)}" + ("" if show_notes else " (--notes to list)"))
    if show_notes:
        for line in plan.notes:
            print(f"  - {line}")
    for line in plan.refusals:
        print(f"REFUSED: {line}")
    for line in problems:
        print(f"INVALID: {line}")
    if plan.refusals or problems:
        print("nothing written" if write else "migration would be refused")
        sys.exit(EXIT_FINDINGS)
    if not write:
        print("dry run: nothing written (--write <dir> to write)")
        return
    try:
        written = tree.write(plan, texts, Path(write))
    except tree.MigrationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    print(f"wrote {len(written)} files to {write}")


def run_config_equivalence(
    v3_dir: str = "",
    baseline: str = "",
    map_file: str = "",
    aliases_file: str = "",
    task_dirs: list[str] | None = None,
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
    checker = eq.Equivalence(Path(v3_dir), map_data, aliases, found)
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
        extra["tasks without a package task.yaml"] = ", ".join(missing)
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
