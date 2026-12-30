"""``msw init``: write this machine's schema 3 host file.

The host file (``~/.msw-machine.yaml``, or ``MSW_MACHINE_CONFIG``) holds what one
host knows about itself: the machine it is, its ``paths`` (``config``, ``data`` ...),
its service endpoints, where its secrets come from and its run policy. ``msw init``
writes it from flags, and asks for the machine, the config tree and the data
directory when they are not given and a terminal is attached.

It never writes a secret's value: a secret is written as ``{secret: <name>}`` (from
``--secret SERVICE.KEY=NAME``), with a comment saying where to define it
(``secrets.<name>: {file: ...}`` or ``{env: ...}``); a secret-like key given a value
with ``--service`` is refused. The file is validated as a run reads it before it is
written, and never inside a config tree: a host file is per host, a tree is shared.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

from murineshiftwork.logic.config_source import ConfigSourceError


class InitError(ConfigSourceError):
    """``msw init`` refused (one line)."""


def default_path() -> Path:
    """Where this host's runs look for the host file: ``MSW_MACHINE_CONFIG``, else
    ``~/.msw-machine.yaml``."""
    from msw_plugin_api.host import HOST_CONFIG_ENV, HOST_CONFIG_FILENAME

    env = os.environ.get(HOST_CONFIG_ENV, "").strip()
    return Path(env).expanduser() if env else Path.home() / HOST_CONFIG_FILENAME


def _tree_holding(path: Path, config: str = "") -> Path | None:
    """The config tree ``path`` would lie in: the tree the host file names, a tree
    migrate wrote (``.msw/``), one with ``machines/`` and ``setups/``, or a v2
    tree."""
    from murineshiftwork.logic.config.io import is_schema3_tree
    from murineshiftwork.logic.config_source import is_v2_tree

    named = Path(config).expanduser().resolve() if config else None
    for parent in path.expanduser().resolve().parents:
        if (
            parent == named
            or (parent / ".msw").is_dir()
            or (is_schema3_tree(parent) and (parent / "setups").is_dir())
            or is_v2_tree(parent)
        ):
            return parent
    return None


def _pairs(items: Sequence[str], flag: str) -> list[tuple[str, str]]:
    out = []
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise InitError(f"{flag} {item}: KEY=VALUE expected")
        out.append((key.strip(), value.strip()))
    return out


def host_document(
    machine: str,
    *,
    config: str = "",
    data: str = "",
    paths: Sequence[str] = (),
    services: Sequence[str] = (),
    camera_agents: Sequence[str] = (),
    secrets: Sequence[str] = (),
    state_write: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """The host file's content and the secret names it references.

    Raises:
        InitError: a flag is malformed, or a secret is given a value.
    """
    from murineshiftwork.config.endpoints import (
        CAMERA_AGENTS_SERVICE,
        CAMERA_AGENTS_TOKEN,
        is_secret_key,
    )

    doc: dict[str, Any] = {"schema_version": 3, "machine": machine}
    path_values = {"config": config, "data": data}
    path_values.update(_pairs(paths, "--path"))
    if any(v for v in path_values.values()):
        doc["paths"] = {k: v for k, v in path_values.items() if v}
    block: dict[str, dict[str, Any]] = {}
    for key, value in _pairs(services, "--service"):
        service, _, name = key.partition(".")
        if not name:
            raise InitError(
                f"--service {key}=...: SERVICE.KEY=VALUE expected (labwatch.url)"
            )
        if is_secret_key(name):
            raise InitError(
                f"--service {key}: a secret's value is never written; give "
                f"--secret {key}=NAME and define secrets.NAME on this host"
            )
        if service == CAMERA_AGENTS_SERVICE:
            raise InitError(
                f"--service {key}: camera agents are --camera-agent AGENT=URL"
            )
        block.setdefault(service, {})[name] = value
    for agent, url in _pairs(camera_agents, "--camera-agent"):
        if agent == CAMERA_AGENTS_TOKEN:
            raise InitError(
                "--camera-agent token: the agents' token is --secret "
                "camera_agents.token=NAME"
            )
        block.setdefault(CAMERA_AGENTS_SERVICE, {})[agent] = {"url": url}
    names = []
    for key, name in _pairs(secrets, "--secret"):
        service, _, field = key.partition(".")
        if not field:
            raise InitError(
                f"--secret {key}=...: SERVICE.KEY=NAME expected (labwatch.token)"
            )
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise InitError(
                f"--secret {key}={name}: a secret name is lower-case letters, digits "
                "and _, starting with a letter"
            )
        block.setdefault(service, {})[field] = {"secret": name}
        names.append(name)
    if block:
        doc["services"] = block
    if state_write:
        doc["policy"] = {"state_write": state_write}
    return doc, sorted(set(names))


def render(doc: dict[str, Any], secret_names: Sequence[str]) -> str:
    """The host file's text, ending with where to define each secret it names."""
    text = "# Host file of this machine, written by `msw init`.\n---\n"
    text += yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    if secret_names:
        text += (
            "# Define each secret on this host (never in a config tree), e.g.:\n"
            "# secrets:\n"
            + "".join(
                f"#   {name}: {{file: ~/.msw-secrets/{name}}}   # or {{env: VARIABLE}}\n"
                for name in secret_names
            )
        )
    return text


def _ask(prompt: Callable[[str], str] | None, label: str, value: str) -> str:
    if value or prompt is None:
        return value
    return prompt(f"{label}: ").strip()


def init_host(
    *,
    machine: str = "",
    config: str = "",
    data: str = "",
    paths: Sequence[str] = (),
    services: Sequence[str] = (),
    camera_agents: Sequence[str] = (),
    secrets: Sequence[str] = (),
    state_write: str = "",
    output: str = "",
    force: bool = False,
    prompt: Callable[[str], str] | None = None,
) -> Path:
    """Write the host file; return its path.

    Raises:
        InitError: no machine, the file exists (without ``force``), it would lie in a
            config tree, a flag is malformed or names a secret's value, or the
            content does not validate.
    """
    from murineshiftwork.config.errors import ConfigError
    from murineshiftwork.config.host import parse_host_file

    machine = _ask(prompt, "machine (as the config's machines/ names it)", machine)
    if not machine:
        raise InitError("give the machine this host is: --machine NAME")
    config = _ask(prompt, "config tree (empty: none)", config)
    data = _ask(prompt, "data directory (empty: none)", data)
    path = Path(output).expanduser() if output else default_path()
    tree = _tree_holding(path, config)
    if tree is not None:
        raise InitError(
            f"{path} is inside the config tree {tree}; a host file is per host: write "
            f"it outside (default {default_path()})"
        )
    if path.exists() and not force:
        raise InitError(f"{path} exists; --force replaces it")
    doc, names = host_document(
        machine,
        config=config,
        data=data,
        paths=paths,
        services=services,
        camera_agents=camera_agents,
        secrets=secrets,
        state_write=state_write,
    )
    try:
        parse_host_file(doc, str(path))
    except ConfigError as exc:
        raise InitError(str(exc)) from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(doc, names), encoding="utf-8")
    return path


def _machine_check(path: Path) -> str:
    """A line on whether the config the new host file names knows its machine."""
    from murineshiftwork.config.host import load_host_file

    from murineshiftwork.logic.config_source import host_config_dir

    host = load_host_file(path)
    tree = host_config_dir(host)
    if not tree:
        return "no paths.config: give the tree with -cd on each command"
    try:
        from murineshiftwork.config.layered import load_layered

        machines = load_layered(Path(tree)).document.machines
    except Exception as exc:  # the tree's own problems are msw config validate's
        return f"paths.config {tree} does not load ({type(exc).__name__}); run msw config validate"
    if host.machine not in machines:
        known = ", ".join(sorted(machines)) or "none"
        return f"warning: machine {host.machine!r} is not in {tree} (machines: {known})"
    return f"machine {host.machine!r} found in {tree}"


def run_init(
    machine: str = "",
    config_dir: str = "",
    data_dir: str = "",
    paths: Sequence[str] = (),
    services: Sequence[str] = (),
    camera_agents: Sequence[str] = (),
    secrets: Sequence[str] = (),
    state_write: str = "",
    output: str = "",
    force: bool = False,
    **_: Any,
) -> None:
    """``msw init``."""
    path = init_host(
        machine=machine,
        config=config_dir,
        data=data_dir,
        paths=paths,
        services=services,
        camera_agents=camera_agents,
        secrets=secrets,
        state_write=state_write,
        output=output,
        force=force,
        prompt=input if sys.stdin.isatty() else None,
    )
    print(f"wrote {path}")
    print(_machine_check(path))
    if output and path != default_path():
        print(f"runs read {default_path()} (or MSW_MACHINE_CONFIG): copy it there")
