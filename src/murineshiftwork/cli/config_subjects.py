"""``msw config check-subjects``: every subject's folder name is the one it had.

A schema 3 subject is keyed by its subject id; its folder name, the string session
paths, LabWatch and every reader use, is built from the key and the identity fields
by the namespace in use (``subject_dir_of``). Before a tree replaces a v2 tree, the
built name must equal today's for every subject. Each source is compared on its own:

- ``--v2 DIR``: every v2 subject file (``subjects/<name>.yaml``, the name is the
  folder name). The tree's subject with the same ``id`` (migrate derives it from the
  v2 name), else the one the name selects, must build the name.
- ``--golden DIR``: every subject a v2 resolved-settings baseline names (its
  ``<task>/<mode>/<setup>/<subject>.json`` file names).
- ``--data DIR``: every folder of a data directory, listed and not read.

A name in a source matches when a subject of the tree builds it. It is a mismatch
when the namespace splits it into a key the tree has, or the subject with its id is
in the tree, but that subject builds another name. Any other name (an archived
subject, a test folder) is "not in the tree" and only counted.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_MISMATCH = 1


@dataclass
class SourceCheck:
    """One source's names against the tree."""

    label: str
    match: int = 0
    absent: list[str] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)


def _builds(document: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Folder name to key, and subject id (``id``) to key, of every subject."""
    from murineshiftwork.config import subject_dir_of

    folders: dict[str, str] = {}
    ids: dict[str, str] = {}
    for key, subject in document.subjects.items():
        folders[subject_dir_of(key, subject.identity)] = key
        if subject.id:
            ids[subject.id] = key
    return folders, ids


def check_names(
    document: Any,
    label: str,
    names: Iterable[str],
    ids: Mapping[str, str] | None = None,
) -> SourceCheck:
    """Compare ``names`` (folder names) with the folder names the tree builds.

    ``ids`` maps a name to the subject ``id`` the tree should hold for it (v2 files).
    """
    from murineshiftwork.config import subject_dir_of
    from murineshiftwork.namespace.paths import split_subject_dir

    folders, by_id = _builds(document)
    out = SourceCheck(label)
    for name in sorted(set(names)):
        if name in folders and (
            ids is None or by_id.get(ids.get(name, ""), folders[name]) == folders[name]
        ):
            out.match += 1
            continue
        key = by_id.get((ids or {}).get(name, ""))
        if key is None and not name.startswith("_"):
            try:
                split, _ = split_subject_dir(name)
            except ValueError:
                split = ""
            key = split if split in document.subjects else None
        if key is None:
            out.absent.append(name)
            continue
        built = subject_dir_of(key, document.subjects[key].identity)
        out.mismatches.append(f"{label}: {name}: subject {key} builds {built!r}")
    return out


def v2_names(v2_dir: Path) -> tuple[list[str], dict[str, str]]:
    """The v2 tree's subject names, and the ``id`` migrate gives each."""
    from murineshiftwork.logic.migrate.tree import entity_id

    names = sorted(p.stem for p in (v2_dir / "subjects").glob("*.yaml"))
    return names, {n: entity_id("subject", n) for n in names}


def golden_names(baseline: Path) -> list[str]:
    """The subjects a baseline names (``<task>/<mode>/<setup>/<subject>.json``)."""
    return sorted({p.stem for p in baseline.glob("*/*/*/*.json")})


def data_names(data_dir: Path) -> list[str]:
    """The folders of a data directory (listed only)."""
    return sorted(p.name for p in data_dir.iterdir() if p.is_dir())


def run_config_check_subjects(
    config_dir: str = "",
    files: list[str] | None = None,
    v2_dir: str = "",
    golden_dir: str = "",
    data_dir: str = "",
    **_: Any,
) -> None:
    """Handler for ``msw config check-subjects``."""
    from murineshiftwork.cli.entities import EntityCommandError, _config

    config = _config(config_dir, files or [])
    document = config.bridge.document
    folders, _ = _builds(document)
    real = [k for k in document.subjects if not k.startswith("_")]
    print(f"tree: {len(document.subjects)} subjects ({len(real)} not test subjects)")
    checks: list[SourceCheck] = []
    for flag, value in (
        ("--v2", v2_dir),
        ("--golden", golden_dir),
        ("--data", data_dir),
    ):
        if value and not Path(value).is_dir():
            raise EntityCommandError(f"{flag} {value}: not a directory")
    if v2_dir:
        names, ids = v2_names(Path(v2_dir))
        checks.append(check_names(document, "v2 tree", names, ids))
    if golden_dir:
        checks.append(check_names(document, "golden", golden_names(Path(golden_dir))))
    if data_dir:
        checks.append(check_names(document, "data", data_names(Path(data_dir))))
    if not checks:
        raise EntityCommandError(
            "msw config check-subjects: give --v2 DIR, --golden DIR or --data DIR"
        )
    failed = False
    for check in checks:
        print(
            f"{check.label}: {check.match} match, {len(check.mismatches)} mismatch, "
            f"{len(check.absent)} not in the tree"
        )
        for line in check.mismatches:
            print(f"MISMATCH {line}", file=sys.stderr)
        failed = failed or bool(check.mismatches)
    sys.exit(EXIT_MISMATCH if failed else EXIT_OK)
