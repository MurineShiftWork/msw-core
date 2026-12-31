"""A run's config in one file: the source bundle ``msw config bundle`` writes and
``msw run -f`` reads.

It holds what a run of one setup, subject, task and mode reads from the config, and
nothing else, each part with the sha256 of its bytes:

- ``entries``: the files the run needs (``contributing_files``: every file a value
  in force or a value it replaced came from, the tasks and procedures its owners'
  overlays name, every file holding the subject's state) as ``{label, kind, sha256,
  text}``, with the tree's labels (``machines/rig-a.yaml``, ``state/...``,
  ``cli:-f[0]:...``), and the files its devices reference (``kind: reference``);
- ``aliases`` and ``map``: the migration's alias table and map;
- ``namespace``: the namespace the run resolved with when the config names a
  built-in one (a spec file is an entry like any referenced file): its reference
  and the spec as JSON text, so the executing host builds folders with that spec
  and not the one it ships;
- ``source``: the tree's revision and whether it was dirty, which the run records.

A run from a bundle loads exactly these texts (``load_bundle``; a text that does not
match its sha256 is refused), so it resolves as the run from the tree would and
gives the same payload hash. It has no tree: state updates are returned, not
written (``state_write: return``), as an agent's run returns them. This is the
offline form of a request carrying its config.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from murineshiftwork.logic.config_source import BUNDLE_VERSION

VERSION: Final = 1


class BundleError(ValueError):
    """A bundle cannot be written or read (one line)."""


def _part(data: bytes) -> dict[str, str]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "text": data.decode("utf-8")}


def make_bundle(config: Any, resolution: Any, run: dict[str, Any]) -> dict[str, Any]:
    """The bundle of one resolved run of ``config`` (a ``run_v3.V3Config``).

    Raises:
        BundleError: an ``-f`` file references a file (it would be read from beside
            the bundle), or the config has no alias table.
    """
    from murineshiftwork.config.layered import bundle_entries, referenced_files
    from murineshiftwork.config.layered_resolve import contributing_files

    loaded = config.bridge.loaded
    carried = getattr(config, "bundle", None)
    if carried is not None:
        # a bundle run's bundle is the bundle itself: same entries and rules (the
        # run was checked against its run), its source and namespace part kept
        return _rebundle(carried, resolution, run)
    references = referenced_files(loaded)
    outside = [r for r in references if Path(r).is_absolute()]
    if outside:
        raise BundleError(
            f"{outside[0]}: a file an -f file references cannot be bundled; put the "
            "-f file's devices in the tree"
        )
    only = contributing_files(resolution, loaded)
    entries = bundle_entries(
        config.root,
        [f.path for f in config.files],
        references=[r for r in references if r in only],
        only=only,
    )
    if not config.migrate["aliases"]:
        raise BundleError("no alias table to bundle (.msw/aliases.yaml or -f)")
    source = loaded.source
    doc: dict[str, Any] = {
        BUNDLE_VERSION: VERSION,
        "run": run,
        "source": {
            "kind": source.kind,
            "revision": source.revision,
            "dirty": source.dirty,
        },
        "aliases": _part(Path(config.migrate["aliases"]).read_bytes()),
    }
    if config.migrate["map"]:
        doc["map"] = _part(Path(config.migrate["map"]).read_bytes())
    _namespace_part(doc, resolution)
    doc["entries"] = entries
    return doc


def _rebundle(bundle: Bundle, resolution: Any, run: dict[str, Any]) -> dict[str, Any]:
    check_run(bundle.run or {}, run)
    source = resolution.run.source
    doc: dict[str, Any] = {
        BUNDLE_VERSION: VERSION,
        "run": run,
        "source": {
            "kind": source.kind,
            "revision": source.revision,
            "dirty": source.dirty,
        },
        "aliases": _part(bundle.aliases),
    }
    if bundle.map_text:
        doc["map"] = _part(bundle.map_text)
    _namespace_part(doc, resolution)
    doc["entries"] = list(bundle.entries)
    return doc


def _namespace_part(doc: dict[str, Any], resolution: Any) -> None:
    """The namespace part: a built-in spec, or the one a bundle run carried
    (re-bundled as it is); a spec file is an entry like any referenced file."""
    ns = resolution.run.namespace
    if ns is not None and ns.source.startswith(("builtin:", "bundle:")):
        from murineshiftwork.config.frozen import thaw

        text = json.dumps(thaw(ns.content), sort_keys=True, ensure_ascii=False)
        doc["namespace"] = {"ref": ns.ref, **_part(text.encode("utf-8"))}


def dump(doc: dict[str, Any]) -> str:
    """The bundle as YAML text (block style, texts as literal blocks)."""

    class _Dumper(yaml.SafeDumper):
        pass

    def text(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
        style = "|" if "\n" in value and not value.startswith((" ", "﻿")) else None
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

    _Dumper.add_representer(str, text)
    return yaml.dump(doc, Dumper=_Dumper, sort_keys=False, allow_unicode=True)


@dataclass(frozen=True)
class Bundle:
    """A bundle read back."""

    entries: list[dict[str, str]]
    aliases: bytes
    map_text: bytes
    source: Any
    namespaces: dict[str, Any] | None = None
    run: dict[str, Any] | None = None


def _checked(doc: dict[str, Any], key: str, where: Path) -> bytes:
    part = doc.get(key)
    if part is None:
        return b""
    data = str(part.get("text", "")).encode("utf-8")
    if hashlib.sha256(data).hexdigest() != part.get("sha256"):
        raise BundleError(f"{where}: {key}: text does not match its sha256")
    return data


def check_run(
    bundle_run: dict[str, Any],
    run: dict[str, Any],
    keys: tuple[str, ...] = ("setup", "subject", "task", "mode"),
) -> None:
    """Refuse a run of a bundle that is not the run it was made for.

    ``bundle_run`` is the bundle's ``run`` (setup, task, the subject key, the mode
    when one was given); ``run`` is the same for the run asked for, the subject as
    its key; only ``keys`` are compared. A bundle holds only the files its own run
    reads, so another setup, subject, task or mode would resolve from a partial
    config.

    Raises:
        BundleError: one line naming each part that differs.
    """
    wrong = [
        f"{key} {run.get(key)!r} (bundle: {bundle_run.get(key)!r})"
        for key in keys
        if (bundle_run.get(key) or None) != (run.get(key) or None)
    ]
    if wrong:
        raise BundleError(
            "the bundle was made for another run: "
            + ", ".join(wrong)
            + "; make a bundle for this run (msw config bundle)"
        )


def read_bundle(path: Path) -> Bundle:
    """Read a bundle file.

    Raises:
        BundleError: another version, no alias table, or a part that does not match
            its sha256 (an entry's is checked by ``load_bundle``).
    """
    from murineshiftwork.config import RunSource

    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if doc.get(BUNDLE_VERSION) != VERSION:
        raise BundleError(
            f"{path}: bundle_version {doc.get(BUNDLE_VERSION)!r}; this msw reads {VERSION}"
        )
    aliases = _checked(doc, "aliases", path)
    if not aliases:
        raise BundleError(f"{path}: no alias table")
    source = doc.get("source") or {}
    namespaces = None
    ns_text = _checked(doc, "namespace", path)
    if ns_text:
        namespaces = {str(doc["namespace"].get("ref")): json.loads(ns_text)}
    return Bundle(
        entries=list(doc.get("entries") or []),
        aliases=aliases,
        map_text=_checked(doc, "map", path),
        namespaces=namespaces,
        run=dict(doc.get("run") or {}),
        source=RunSource(
            kind="bundle", revision=source.get("revision"), dirty=source.get("dirty")
        ),
    )
