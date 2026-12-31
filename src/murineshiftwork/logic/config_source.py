"""Where a command's schema 3 config comes from: the config tree and the run's own files.

The tree is ``-cd/--config-dir`` when given, else the host file's ``paths.config``.
The run's own files (``-f``, repeatable) are loaded after the tree in the order given;
with no tree they are the whole config (a run from files alone).

The migration's alias table (v2 task keys to schema 3 paths, read backwards because
the task packages still read v2 keys) and its map ship inside the tree, in
``.msw/aliases.yaml`` and ``.msw/map.yaml`` (:data:`TREE_ALIASES`,
:data:`TREE_MAP`). A run from files alone takes them from its ``-f`` files: a file
holding ``alias_version`` is the alias table, one holding ``map_version`` the map;
they are not config fragments, and the ``n`` of a config file's provenance label
``cli:-f[n]`` counts the config files only. An ``-f`` alias table or map replaces the
tree's.

A file holding ``bundle_version`` is a source bundle (``msw config bundle``): the
run's tree files and ``-f`` files, the files its devices reference, the alias table
and the map, each with its sha256. It is the run's whole config: given with ``-cd``
or other ``-f`` files it is refused, and the host file's ``paths.config`` is not read.

A v2 tree (``setups/``, ``subjects/`` or ``tasks/`` without the schema 3 marks) is
refused in one line by every command except the migrate tools: :data:`V2_TREE`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

TREE_META: Final = ".msw"
"""The tree's folder of files that are no config fragments (the loader never reads it)."""
TREE_ALIASES: Final = f"{TREE_META}/aliases.yaml"
TREE_MAP: Final = f"{TREE_META}/map.yaml"

V2_TREE: Final = "v2 config tree: run msw config migrate"
"""The one line every command but the migrate tools prints for a v2 tree."""

BUNDLE_VERSION: Final = "bundle_version"
"""The top-level key of a source bundle file (``msw config bundle``)."""

NOT_YET: Final = "not available for schema 3 yet"
"""The one line a command without a schema 3 path prints for a schema 3 tree."""

_V2_DIRS: Final = ("setups", "subjects", "tasks")


class ConfigSourceError(ValueError):
    """The command's config cannot be found or is not a schema 3 config."""


class V2TreeError(ConfigSourceError):
    """The config dir is a v2 tree."""

    def __init__(self, where: str = "") -> None:
        super().__init__(f"{V2_TREE} ({where})" if where else V2_TREE)


def is_v2_tree(config_dir: str | Path) -> bool:
    """Whether ``config_dir`` is a v2 config tree: a v2 section directory and not a
    schema 3 tree."""
    from murineshiftwork.logic.config.io import is_schema3_tree

    root = Path(config_dir)
    if not str(config_dir) or not root.is_dir() or is_schema3_tree(root):
        return False
    return any((root / d).is_dir() for d in _V2_DIRS)


def host_config_dir(host: Any = None, *, strict: bool = False) -> str:
    """The host file's ``paths.config`` (``~`` and ``${paths.<name>}`` expanded), or
    ``""`` without a host file or that key.

    Raises:
        ConfigSourceError: ``strict`` and the host file is there but cannot be read
            or does not validate (a host file that is not there is no error: the
            run's bind names it).
    """
    from msw_plugin_api.interpolate import InterpolationError, interpolate

    if host is None:
        from msw_plugin_api.host import SOURCE_LEGACY, HostConfigError, host_config_path
        from murineshiftwork.config.host import load_host_file

        try:
            location = host_config_path()
            # only a missing host file (or the old flat one) is "no host file"; one
            # that is there but does not validate is reported with its own error
            if location.source == SOURCE_LEGACY or not location.exists:
                return ""
            host = load_host_file(location.path)
        except (HostConfigError, ValueError) as exc:
            if strict:
                raise ConfigSourceError(str(exc)) from exc
            return ""
    value = (host.paths or {}).get("config") or ""
    if not value:
        return ""
    try:
        value = interpolate(value, host.paths)
    except InterpolationError as exc:
        raise ConfigSourceError(f"host file paths.config: {exc}") from exc
    return str(Path(value).expanduser())


@dataclass(frozen=True)
class ConfigSource:
    """The schema 3 config of one command."""

    root: Path | None
    """The config tree; None for a run from files alone."""
    root_from: str = ""
    """What chose the tree: ``-cd`` or ``host paths.config``."""
    files: tuple[str, ...] = ()
    """The run's own config files (``-f``), in order, alias table and map left out."""
    aliases: Path | None = None
    map_file: Path | None = None
    bundle: Path | None = None
    """A source bundle (``msw config bundle``): the run's whole config, alias table
    and map included."""


def _document_kind(path: Path) -> str:
    """``aliases``, ``map``, ``bundle`` or ``config`` by the file's top-level keys."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError):
        return "config"  # the loader reports it, with its line
    if isinstance(data, dict):
        if "alias_version" in data:
            return "aliases"
        if "map_version" in data:
            return "map"
        if BUNDLE_VERSION in data:
            return "bundle"
    return "config"


def _bundle_source(config_dir: str, files: Sequence[str]) -> ConfigSource | None:
    """The source of a run from a bundle: the bundle alone, no tree (the host
    file's ``paths.config`` is not read).

    Raises:
        ConfigSourceError: a bundle with ``-cd`` or with other ``-f`` files.
    """
    bundles = [
        f for f in files if Path(f).is_file() and _document_kind(Path(f)) == "bundle"
    ]
    if not bundles:
        return None
    if config_dir.strip() or len(files) > 1:
        raise ConfigSourceError(
            f"-f {bundles[0]}: a bundle is the run's whole config; give it alone, "
            "without -cd and other -f files"
        )
    return ConfigSource(root=None, bundle=Path(bundles[0]))


def config_source(
    config_dir: str = "",
    files: Sequence[str] = (),
    *,
    host: Any = None,
    need_aliases: bool = True,
) -> ConfigSource:
    """The tree and files of a command: ``-cd``, else the host file's
    ``paths.config``; then the ``-f`` files.

    Raises:
        V2TreeError: the tree is a v2 tree.
        ConfigSourceError: no tree and no files, a missing tree or file, a
            directory that is no schema 3 tree, or (``need_aliases``) no alias
            table.
    """
    from murineshiftwork.logic.config.io import is_schema3_tree

    bundled = _bundle_source(config_dir, files)
    if bundled is not None:
        return bundled
    tree = config_dir.strip()
    root_from = "-cd" if tree else ""
    if not tree:
        tree = host_config_dir(host, strict=True)
        root_from = "host paths.config" if tree else ""
    root = Path(tree).expanduser() if tree else None
    if root is not None:
        if not root.is_dir():
            raise ConfigSourceError(f"config dir {root} ({root_from}) not found")
        if is_v2_tree(root):
            raise V2TreeError(str(root))
        if not is_schema3_tree(root):
            raise ConfigSourceError(
                f"{root} ({root_from}) is not a schema 3 config tree (no machines/)"
            )
    aliases = map_file = None
    config_files: list[str] = []
    for name in files:
        path = Path(name)
        if not path.is_file():
            raise ConfigSourceError(f"-f {name}: file not found")
        kind = _document_kind(path)
        if kind == "aliases":
            aliases = path
        elif kind == "map":
            map_file = path
        else:
            config_files.append(name)
    if root is None and not files:
        raise ConfigSourceError(
            "no config: give the config tree (-cd DIR, or paths.config in the host "
            "file) or the run's files (-f FILE)"
        )
    if root is not None:
        if aliases is None and (root / TREE_ALIASES).is_file():
            aliases = root / TREE_ALIASES
        if map_file is None and (root / TREE_MAP).is_file():
            map_file = root / TREE_MAP
    if need_aliases and aliases is None:
        raise ConfigSourceError(
            f"{root}: no {TREE_ALIASES} (msw config migrate writes it)"
            if root is not None
            else "a run from -f files alone needs the alias table: add "
            f"-f <tree>/{TREE_ALIASES}"
        )
    return ConfigSource(
        root=root,
        root_from=root_from,
        files=tuple(config_files),
        aliases=aliases,
        map_file=map_file,
    )
