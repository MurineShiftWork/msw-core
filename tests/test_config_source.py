"""Where a command's schema 3 config comes from: -cd or the host file's paths.config,
the run's -f files, and the alias table and map in the tree's .msw/ or among -f."""

from __future__ import annotations

from pathlib import Path

import pytest

from murineshiftwork.logic.config_source import (
    TREE_ALIASES,
    TREE_MAP,
    V2_TREE,
    ConfigSourceError,
    V2TreeError,
    config_source,
    host_config_dir,
    is_v2_tree,
)


def _tree(root: Path, *, aliases: bool = True) -> Path:
    (root / "machines").mkdir(parents=True)
    (root / "setups").mkdir()
    if aliases:
        (root / ".msw").mkdir()
        (root / TREE_ALIASES).write_text("alias_version: 1\n", encoding="utf-8")
        (root / TREE_MAP).write_text("map_version: 1\n", encoding="utf-8")
    return root


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host file naming a tree as paths.config; no v2 machine config."""
    path = tmp_path / "host.yaml"
    path.write_text("schema_version: 3\nmachine: rig-a\n", encoding="utf-8")
    monkeypatch.setenv("MSW_MACHINE_CONFIG", str(path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return path


def _host_names(path: Path, config: Path | str) -> None:
    path.write_text(
        f"schema_version: 3\nmachine: rig-a\npaths:\n  config: {config}\n",
        encoding="utf-8",
    )


def test_the_tree_is_minus_cd_else_the_host_files_paths_config(
    tmp_path: Path, host: Path
) -> None:
    from_host = _tree(tmp_path / "from-host")
    given = _tree(tmp_path / "given")
    _host_names(host, from_host)
    source = config_source()
    assert (source.root, source.root_from) == (from_host, "host paths.config")
    assert source.aliases == from_host / TREE_ALIASES
    assert source.map_file == from_host / TREE_MAP
    source = config_source(str(given))
    assert (source.root, source.root_from) == (given, "-cd")


def test_paths_config_may_use_the_hosts_other_paths(tmp_path: Path, host: Path) -> None:
    tree = _tree(tmp_path / "cfg" / "tree")
    host.write_text(
        "schema_version: 3\nmachine: rig-a\npaths:\n"
        f"  root: {tmp_path / 'cfg'}\n  config: ${{paths.root}}/tree\n",
        encoding="utf-8",
    )
    assert host_config_dir() == str(tree)


def test_a_v2_tree_is_refused_in_one_line(tmp_path: Path, host: Path) -> None:
    v2 = tmp_path / "v2"
    (v2 / "setups").mkdir(parents=True)
    assert is_v2_tree(v2)
    with pytest.raises(V2TreeError) as info:
        config_source(str(v2))
    assert str(info.value) == f"{V2_TREE} ({v2})"
    _host_names(host, v2)
    with pytest.raises(V2TreeError):
        config_source()


def test_a_dir_that_is_no_tree_is_named(tmp_path: Path, host: Path) -> None:
    with pytest.raises(ConfigSourceError, match="not found"):
        config_source(str(tmp_path / "missing"))
    (tmp_path / "empty").mkdir()
    with pytest.raises(ConfigSourceError, match="not a schema 3 config tree"):
        config_source(str(tmp_path / "empty"))


def test_a_tree_without_its_alias_table_is_refused(tmp_path: Path, host: Path) -> None:
    tree = _tree(tmp_path / "tree", aliases=False)
    with pytest.raises(ConfigSourceError, match=r"no \.msw/aliases\.yaml"):
        config_source(str(tree))
    assert config_source(str(tree), need_aliases=False).aliases is None


def test_files_alone_take_the_alias_table_and_map_from_their_files(
    tmp_path: Path, host: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("schema_version: 3\n", encoding="utf-8")
    aliases = tmp_path / "aliases.yaml"
    aliases.write_text("alias_version: 1\n", encoding="utf-8")
    mapping = tmp_path / "map.yaml"
    mapping.write_text("map_version: 1\n", encoding="utf-8")
    source = config_source("", [str(config), str(aliases), str(mapping)])
    assert source.root is None
    assert source.files == (str(config),)  # alias table and map are no fragments
    assert (source.aliases, source.map_file) == (aliases, mapping)
    with pytest.raises(ConfigSourceError, match="needs the alias table"):
        config_source("", [str(config)])


def test_an_alias_table_among_the_files_replaces_the_trees(
    tmp_path: Path, host: Path
) -> None:
    tree = _tree(tmp_path / "tree")
    aliases = tmp_path / "aliases.yaml"
    aliases.write_text("alias_version: 1\n", encoding="utf-8")
    source = config_source(str(tree), [str(aliases)])
    assert (source.aliases, source.map_file) == (aliases, tree / TREE_MAP)


def test_no_tree_and_no_files_is_refused(tmp_path: Path, host: Path) -> None:
    with pytest.raises(ConfigSourceError, match="no config: give the config tree"):
        config_source()
    with pytest.raises(ConfigSourceError, match="file not found"):
        config_source("", [str(tmp_path / "x.yaml")])


def test_a_host_file_that_does_not_validate_is_named_not_taken_as_missing(
    tmp_path: Path, host: Path
) -> None:
    host.write_text(
        f"schema_version: 3\nmachine: rig-a\npaths:\n  config: {_tree(tmp_path / 't')}\n"
        "services:\n  camera_agents:\n    cam-a: x\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigSourceError, match="a camera agent is") as exc:
        config_source()
    assert "\n" not in str(exc.value)
    assert "no config" not in str(exc.value)
    assert host_config_dir() == ""  # the lenient lookup still gives no tree


def test_only_a_missing_host_file_is_no_host_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MSW_MACHINE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert host_config_dir(strict=True) == ""
    with pytest.raises(ConfigSourceError, match="no config: give the config tree"):
        config_source()
