"""Bind a resolved schema 3 run on the host that executes it.

Resolve gives a :class:`~murineshiftwork.config.ResolvedRun` that any host could
execute: no host paths, no endpoints, no secret values, no device nodes. Bind applies
this host's file (``~/.msw-machine.yaml``) to it and derives what execution needs:

1. **Machine.** The host file names the machine this host is; a run for another
   machine is refused.
2. **Versions.** The packages the run was resolved with, the claims it was validated
   with and the task package's defaults are compared with this host's. A difference
   refuses the run, or only warns under ``policy.package_mismatch: warn``.
3. **Services.** The machine (config) declares its services; where each one is
   (``url``) and the secrets it carries come from this host only: the host file's
   ``services``, then ``--host-set``. A config cannot point a host secret at an
   address of its choosing, so an endpoint or a secret reference in the config is
   refused. A host file endpoint for a service the machine does not declare is left
   out with a warning; a ``--host-set`` one is refused.
   **Camera agents** are a host service of their own: the config names agents only
   (the keys of ``agents`` in the file a camera group references), and the host
   file's ``services.camera_agents`` gives each one's ``url`` and the ``token``
   sent to all of them (``{secret: <name>}``). A named agent without an address
   refuses the run; :meth:`BoundRun.with_camera_agents` adds both to the groups
   handed to the camera backends. The machine does not declare this service.
4. **Claims.** Every camera group's settings, every service and every hook block of
   the run must have an installed claimant and validate against it. Resolve only
   warns about an unclaimed section, since a server may resolve for a host with
   other plugins; here the run is about to execute, so it is an error.
5. **Paths.** ``${paths.<name>}`` is expanded in devices, services and settings
   with this host's ``paths``; an undefined name is an error. ``${env:VAR}`` is
   refused in config values: it would copy any variable of the host (secrets
   included) into the settings, the session records and what is pushed. The host
   file's own values (``paths``, ``services``) may use it.
6. **Ports.** ``port_by_path`` becomes the device node it links to (Linux). When
   the link is missing the run is refused, unless bound for a simulated run.
7. **Secrets.** Every ``{secret: name}`` is filled from this host (host file
   definition, ``MSW_SECRET_<NAME>``, ``~/.msw-secrets/<name>``). A missing secret
   refuses the run. Values are never written to the record.
8. **Derived.** A port's reward substance is provenance: it records which liquid
   the run used, so the data can be read later; it never refuses a run. A task run
   whose liquid-reward port names another substance than its valve's calibration
   warns in one line per port (:attr:`BoundRun.substance_mismatches`; the run's
   prechecks record it in ``run.json``). Procedures (flush, the liquid
   calibrations), calibration tasks and setup check runs (``msw action``
   valve_pulse and valve_flush, ``msw hardware check``) are not compared: they prime
   or measure the lines, whatever the config says is in them. A procedure's valve list (``procedures.<p>.valves``: a
   flush preset's, or ``-ts VALVE_NUMBERS``) naming a valve the box does not declare
   is refused (:func:`undeclared_valves`): that valve may be an air line or not
   connected at all. Valve fits per calibrated valve, with their age against the
   calibration policy, and the stage controller settings, through the same code v2
   uses, so a bound run executes as v2 would.

**Run-only host values (``--host-set KEY=VALUE``)** are merged over the host file for
one run: ``paths.<name>``, ``services.<service>.<key>`` and
``services.camera_agents.<agent>.url``, strings only. A secret
is never taken from the command line (it would land in shell history and process
lists): a key such as ``token`` is refused. ``bound.json`` names each key so set,
with origin ``cli:--host-set``, and in ``endpoints`` every host key that supplied an
endpoint with its origin.

The result is a :class:`BoundRun`; :meth:`BoundRun.to_record` is ``bound.json``.
"""

from __future__ import annotations

import difflib
import re
import socket
import sys
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Final

BY_PATH: Final = "/dev/serial/by-path/"
SERIAL_TYPES: Final = frozenset({"bpod", "pulsepal", "stage_tower", "scale"})
VALVE_SAMPLE_UL: Final = (1.0, 2.0, 5.0)
HOST_SET_ORIGIN: Final = "cli:--host-set"
HOST_FILE_ORIGIN: Final = "host file"
CAMERA_AGENTS: Final = "camera_agents"
VALVE_CALIBRATIONS: Final = frozenset(
    {"calibrate_liquid_static", "calibrate_liquid_dynamic"}
)
"""Procedures that measure valve calibrations with the port's reward substance."""
CALIBRATION_TASK_PREFIX: Final = "_calibration"
"""Tasks named so calibrate the rig; their runs are not compared for substance."""
"""Host service of the camera agents: ``<agent>: {url}`` and ``token``."""
CAMERA_AGENTS_TOKEN: Final = "token"
SECRETS_OF_CAMERAS: Final = "cameras"
"""``bind(secrets_for=...)``: the camera devices and the camera agents' token."""
#: a ``--host-set`` key part that names a secret: refused on the command line
_SECRET_WORDS: Final = re.compile(
    r"token|secret|password|passwd|credential|api_?key", re.IGNORECASE
)
_HOST_SET_KEY: Final = re.compile(
    r"(?P<section>paths)\.(?P<name>[A-Za-z0-9_-]+)"
    r"|(?P<svc_section>services)\.(?P<service>[A-Za-z0-9_-]+)\.(?P<key>[A-Za-z0-9_-]+)"
    r"|services\.camera_agents\.(?P<agent>[A-Za-z0-9_-]+)\.url"
)
_INTERPOLATION: Final = re.compile(r"\$\$|\$\{([^}]*)\}")


class HostSetError(ValueError):
    """A ``--host-set`` item is malformed, names a key it may not set, or a secret."""


def parse_host_set(items: Any) -> dict[str, str]:
    """``--host-set KEY=VALUE`` items as ``{key: value}``, in order given.

    Keys are ``paths.<name>``, ``services.<service>.<key>`` or
    ``services.camera_agents.<agent>.url``; values are strings,
    taken as given (an empty value is refused). A key that names a secret
    (``token``, ``password``, ``api_key`` ...) is refused: secrets are named in the
    host file and read from where it says, never given on the command line.

    Raises:
        HostSetError: with every reason, one item per line.
    """
    out: dict[str, str] = {}
    problems: list[str] = []
    for item in items or ():
        key, sep, value = str(item).partition("=")
        key = key.strip()
        if not sep or not key:
            problems.append(f"--host-set {item!r}: expected KEY=VALUE")
            continue
        match = _HOST_SET_KEY.fullmatch(key)
        if match is None:
            problems.append(
                f"--host-set {key}: only paths.<name>, services.<service>.<key> and "
                "services.camera_agents.<agent>.url are host values"
            )
            continue
        if match.group("service") == CAMERA_AGENTS and match.group("key") != (
            CAMERA_AGENTS_TOKEN
        ):
            problems.append(
                f"--host-set {key}: a camera agent's address is "
                f"services.{CAMERA_AGENTS}.<agent>.url"
            )
            continue
        if any(_SECRET_WORDS.search(part) for part in key.split(".")[1:]):
            problems.append(
                f"--host-set {key}: secrets are never given on the command line; "
                "name them in the host file"
            )
            continue
        if not value:
            problems.append(f"--host-set {key}: empty value")
            continue
        if key in out and out[key] != value:
            problems.append(f"--host-set {key}: given twice with different values")
            continue
        out[key] = value
    if problems:
        raise HostSetError("\n".join(problems))
    return out


def apply_host_set(host: Any, values: Mapping[str, str]) -> Any:
    """The host file with ``values`` (:func:`parse_host_set`) merged over it.

    Raises:
        HostSetError: a value would replace a secret reference of the host file.
    """
    if not values:
        return host
    paths = dict(host.paths)
    services = {name: dict(block or {}) for name, block in host.services.items()}
    for key, value in values.items():
        parts = key.split(".")
        if parts[0] == "paths":
            paths[parts[1]] = value
            continue
        block = services.setdefault(parts[1], {})
        if len(parts) == 4:  # services.camera_agents.<agent>.url
            block[parts[2]] = {**dict(block.get(parts[2]) or {}), parts[3]: value}
            continue
        if _is_secret_ref(block.get(parts[2])):
            raise HostSetError(
                f"--host-set {key}: the host file names a secret there; secrets "
                "are never given on the command line"
            )
        block[parts[2]] = value
    return host.model_copy(update={"paths": paths, "services": services})


class BindError(Exception):
    """The run cannot be bound on this host; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        if len(self.problems) == 1:  # one reason: one line
            super().__init__(f"the run cannot be bound on this host: {problems[0]}")
            return
        super().__init__(
            "the run cannot be bound on this host:\n"
            + "\n".join(f"  - {p}" for p in problems)
        )


@dataclass(frozen=True)
class ValveFit:
    """One calibrated valve, ready to turn a volume into an open time."""

    number: int
    fit_model: str
    measured_at: str
    age_days: int | None
    stale: bool
    stored: bool
    s_for_ul: Callable[[float], float] = field(repr=False, compare=False)

    def record(self) -> dict[str, Any]:
        samples: dict[str, Any] = {}
        for volume in VALVE_SAMPLE_UL:
            try:
                samples[str(volume)] = round(float(self.s_for_ul(volume)), 6)
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                samples[str(volume)] = f"<{type(exc).__name__}: {exc}>"
        return {
            "fit_model": self.fit_model,
            "stored_fit": self.stored,
            "measured_at": self.measured_at,
            "age_days": self.age_days,
            "stale": self.stale,
            "s_for_ul": samples,
        }


@dataclass(frozen=True)
class BoundRun:
    """A resolved run with this host's facts applied.

    Attributes:
        run: the resolved run, unchanged.
        machine: this host's machine name (the run's).
        paths: this host's ``paths``, expanded.
        devices: the run's devices, paths expanded.
        boxes: the run's boxes.
        services: the machine's services with this host's endpoints.
        settings: the run's settings, paths expanded.
        ports: role to the port execution opens, for every serial device used.
        valves: calibrated valves of the box, by number.
        stage: the stage controller settings, when the setup uses a stage.
        secrets: secret name to where it was read from (never the value).
        warnings: what bind accepted but the operator should know.
        simulated: bound for a simulated run (missing device links allowed).
        host_set: host keys this run set on the command line (``--host-set``), to
            their origin; values are in ``paths`` and ``services``.
        camera_agents: camera device to group name to the agents the group names,
            each with this host's ``{url}``.
        endpoints: each host key that supplied an endpoint (``services.<s>.url``,
            ``services.camera_agents.<agent>.url``) to its origin (``host file``
            or ``cli:--host-set``).
        substance_mismatches: one line per liquid-reward port whose substance is
            not its valve calibration's, for a task run (also in ``warnings``).
    """

    run: Any
    machine: str
    paths: dict[str, str]
    devices: dict[str, Any]
    boxes: dict[str, Any]
    services: dict[str, Any]
    settings: dict[str, Any]
    ports: dict[str, str]
    valves: dict[int, ValveFit]
    stage: dict[str, Any] | None
    secrets: dict[str, str]
    warnings: tuple[str, ...]
    simulated: bool
    host_set: dict[str, str] = field(default_factory=dict)
    camera_agents: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    endpoints: dict[str, str] = field(default_factory=dict)
    substance_mismatches: tuple[str, ...] = ()
    _filled: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def with_camera_agents(self, groups: list[Any]) -> list[Any]:
        """Camera groups (v2 ``CameraGroup``) with what this host adds to the
        settings of a group that names agents: ``agents`` (name to ``{url}``) and
        ``token`` (the secret value), when the host file names one.

        Groups are matched by name across the run's camera devices; the result is
        for the camera backends only, never for a record.
        """
        by_group: dict[str, dict[str, Any]] = {}
        for device in self.camera_agents.values():
            for name, agents in device.items():
                by_group.setdefault(name, agents)
        token = (self._filled.get(CAMERA_AGENTS) or {}).get(CAMERA_AGENTS_TOKEN)
        out = []
        for group in groups:
            named = by_group.get(group.name)
            if named is None:
                out.append(group)
                continue
            extra: dict[str, Any] = {"agents": {k: dict(v) for k, v in named.items()}}
            if token is not None:
                extra["token"] = token
            out.append(
                group.model_copy(update={"settings": {**group.settings, **extra}})
            )
        return out

    def secret_filled(self, section: str) -> Any:
        """``devices``, ``services`` or ``settings`` with secret values in place.

        Values are :class:`msw_plugin_api.secrets.SecretValue` (masked in ``repr``);
        pass them to the device or service that needs them, never to a log.
        """
        return self._filled[section]

    def valve_s_for_ul(self, port: int | str, volume_ul: float) -> float:
        """Open time in seconds for ``volume_ul`` from valve ``port``.

        Raises:
            ValueError: the valve has no calibration.
        """
        fit = self.valves.get(int(port))
        if fit is None:
            raise ValueError(
                f"valve {port!r} has no calibration on box "
                f"{self.run.uses.get('box')!r}; calibrated: {sorted(self.valves)}"
            )
        return fit.s_for_ul(volume_ul)

    def to_record(self, bound_at: datetime) -> Any:
        """``bound.json`` as msw-io's :class:`~murineshiftwork.session_model.BoundRecord`.

        ``host.warnings`` holds what bind accepted with a warning (a package
        mismatch under ``policy.package_mismatch: warn``, an unused host service, a
        stale calibration), so the record says what the run was bound despite.
        """
        import getpass

        from murineshiftwork.config.frozen import thaw
        from murineshiftwork.session_model import BoundRecord

        names = thaw(self.run.uses)
        return BoundRecord(
            run_id=str(self.run.run_id),
            payload_sha256=self.run.payload_sha256,
            bound_at=bound_at,
            host={
                "hostname": _host_name(),
                "platform": sys.platform,
                "user": getpass.getuser(),
                "machine": self.machine,
                "simulated": self.simulated,
                **({"overrides": dict(self.host_set)} if self.host_set else {}),
                "warnings": list(self.warnings),
            },
            packages={
                k: v for k, v in _installed(thaw(self.run.packages)).items() if v
            },
            device_nodes={names[role]: port for role, port in self.ports.items()},
            paths=dict(self.paths),
            services={
                **{
                    name: str(block.get("url") or "")
                    for name, block in self.services.items()
                    if isinstance(block, Mapping)
                },
                **{
                    f"{CAMERA_AGENTS}.{agent}": str(entry["url"])
                    for groups in self.camera_agents.values()
                    for agents in groups.values()
                    for agent, entry in agents.items()
                },
            },
            endpoints=dict(self.endpoints),
            secrets=dict(self.secrets),
            valves={str(n): v.record() for n, v in sorted(self.valves.items())},
        )


# ---------------------------------------------------------------------- bind


def bind(
    run: Any,
    host: Any = None,
    *,
    simulate: bool = False,
    defaults_sha256: str | None = None,
    claims: Any = None,
    now: datetime | None = None,
    host_set: Any = (),
    secrets_for: Collection[str] | None = None,
) -> BoundRun:
    """Bind ``run`` with this host's file (``host``, else the host lookup).

    Args:
        run: the :class:`~murineshiftwork.config.ResolvedRun`.
        host: the :class:`~murineshiftwork.config.host.HostFile`; loaded from this
            host's lookup when not given. Secrets are resolved against this host
            file's definitions, not whichever file the default lookup finds.
        simulate: bind for a simulated run: a missing ``port_by_path`` link is a
            warning, and the port is left as the by-path name.
        defaults_sha256: the hash of this host's task package defaults, to compare
            with the run's; not compared when not given.
        claims: the claim set (discovered when not given).
        now: the time valve calibrations are aged against.
        host_set: ``--host-set KEY=VALUE`` items, merged over the host file for
            this run (:func:`parse_host_set`).
        secrets_for: fill only the secrets of these parts of the run, each a
            section (``devices``, ``services``, ``settings``, ``camera_agents``),
            one entry of it (``devices.cams-1``) or ``cameras`` (every camera
            device and the camera agents' token); every secret when not given.
            A command that uses part of the run (``msw cameras check``) asks for
            that part only, so an unset secret it never sends does not refuse it.
            :meth:`BoundRun.secret_filled` then holds the filled parts only.

    Raises:
        BindError: with every reason the run cannot be bound.
        HostFileError: no valid host file.
    """
    from murineshiftwork.config.claims import (
        check_document,
        check_settings,
        claim_set,
        run_claims_sha256,
        used_claims,
    )
    from murineshiftwork.config.frozen import thaw
    from murineshiftwork.config.host import load_host_file

    host = load_host_file() if host is None else host
    try:
        set_values = parse_host_set(host_set)
        host = apply_host_set(host, set_values)
    except HostSetError as exc:
        raise BindError(str(exc).splitlines()) from exc
    claims = claim_set() if claims is None else claims
    problems: list[str] = []
    warnings: list[str] = []

    # 1. machine
    if host.machine != run.machine.name:
        raise BindError(
            [
                f"the run is for machine {run.machine.name!r}; this host is "
                f"{host.machine!r} (host file)"
            ]
        )

    # 2. versions
    mismatches = _version_mismatches(thaw(run.packages))
    devices_raw = thaw(run.devices)
    settings_raw = thaw(run.settings)
    host_services = dict(host.services)
    agents_block = dict(host_services.pop(CAMERA_AGENTS, None) or {})
    services, from_host = _merge_services(
        thaw(run.machine.services),
        host_services,
        problems,
        warnings,
        run_only={
            k
            for k in set_values
            if k.startswith("services.") and not k.startswith(_AGENT_KEY_PREFIX)
        },
    )
    machine_doc = {"devices": devices_raw, "services": services}
    local = run_claims_sha256(used_claims(claims, machine_doc, settings_raw))
    if run.claims_sha256 and local != run.claims_sha256:
        mismatches.append(
            "the config section claims differ from the ones the run was validated "
            "with (a plugin of another version, or one missing here)"
        )
    if (
        defaults_sha256
        and run.defaults_sha256
        and defaults_sha256 != run.defaults_sha256
    ):
        mismatches.append(
            "the task package defaults differ from the ones the run was resolved with"
        )
    if mismatches:
        if host.policy.package_mismatch == "warn":
            warnings += [f"{m} (policy: warn)" for m in mismatches]
        else:
            problems += mismatches

    # 4. claims: unclaimed is an error here
    findings = check_document(
        {"machines": {run.machine.name: machine_doc}}, claims
    ) + check_settings(settings_raw, claims)
    for finding in findings:
        if finding.code == "entry-point":
            warnings.append(str(finding))
        elif finding.code == "unclaimed" or finding.severity == "error":
            problems.append(str(finding))

    # 5. paths
    paths = _expand_paths(host.paths, problems)
    devices = _expand(devices_raw, paths, "devices", problems)
    services = {
        name: {
            key: _expand(
                value,
                paths,
                f"services.{name}.{key}",
                problems,
                host=(name, key) in from_host,
            )
            for key, value in block.items()
        }
        for name, block in services.items()
    }
    settings = _expand(settings_raw, paths, "settings", problems)
    camera_agents = _camera_agents(devices, agents_block, paths, set_values, problems)
    endpoints = {
        f"services.{name}.{key}": _origin(f"services.{name}.{key}", set_values)
        for name, key in sorted(from_host)
        if _is_endpoint(key)
    } | {
        key: _origin(key, set_values)
        for key in sorted(
            f"{_AGENT_KEY_PREFIX}{agent}.url"
            for groups in camera_agents.values()
            for agents in groups.values()
            for agent in agents
        )
    }

    # 6. ports
    ports = _ports(
        thaw(run.uses), devices, run.machine.os, simulate, problems, warnings
    )

    # 7. secrets
    sections: dict[str, Any] = {
        "devices": devices,
        "services": services,
        "settings": settings,
    }
    if camera_agents and agents_block.get(CAMERA_AGENTS_TOKEN) is not None:
        sections[CAMERA_AGENTS] = {
            CAMERA_AGENTS_TOKEN: agents_block[CAMERA_AGENTS_TOKEN]
        }
    if secrets_for is not None:
        sections = _secret_parts(sections, secrets_for)
    secrets, filled = _secrets(sections, problems, host)

    # 8. derived
    boxes = thaw(run.boxes)
    box = boxes.get(thaw(run.uses).get("box"), {}) if run.uses.get("box") else {}
    substances = tuple(_substances(box)) if _compares_substance(run) else ()
    warnings += substances
    problems += undeclared_valves(run)
    valves = _valves(box, settings, now, problems, warnings)
    stage = _stage(thaw(run.uses), devices, problems)

    if problems:
        raise BindError(problems)
    return BoundRun(
        run=run,
        machine=host.machine,
        paths=paths,
        devices=devices,
        boxes=boxes,
        services=services,
        settings=settings,
        ports=ports,
        valves=valves,
        stage=stage,
        secrets=secrets,
        warnings=tuple(warnings),
        substance_mismatches=substances,
        simulated=simulate,
        host_set={key: HOST_SET_ORIGIN for key in set_values},
        camera_agents=camera_agents,
        endpoints=endpoints,
        _filled=filled,
    )


# ---------------------------------------------------------------------- steps


def _installed(packages: Mapping[str, str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for dist in sorted(packages):
        try:
            out[dist] = version(dist)
        except PackageNotFoundError:
            out[dist] = None
    return out


def _version_mismatches(packages: Mapping[str, str]) -> list[str]:
    out = []
    for dist, here in _installed(packages).items():
        wanted = packages[dist]
        if here is None:
            out.append(f"{dist} {wanted} resolved the run; it is not installed here")
        elif here != wanted:
            out.append(f"{dist} {wanted} resolved the run; this host has {here}")
    return out


def _merge_services(
    machine: Mapping[str, Any],
    host: Mapping[str, Any],
    problems: list[str],
    warnings: list[str],
    run_only: set[str] = frozenset(),  # type: ignore[assignment]
) -> tuple[dict[str, Any], set[tuple[str, str]]]:
    """The machine's services with the host's endpoints and secrets filled in, and
    the ``(service, key)`` pairs the host supplied.

    The machine block (config) may not hold an endpoint (``url``, ``*_url``) or a
    secret reference: those come from the host only. A host file endpoint for a
    service the machine does not declare is left out with a warning (the host file
    serves every config on the host, and a config that does not use a service runs
    without it); a ``--host-set`` one (``run_only``) is refused, as it names this run.
    """
    out = {name: dict(block or {}) for name, block in machine.items()}
    for name, block in sorted(out.items()):
        for key, value in block.items():
            if _is_endpoint(key) or _has_secret_ref(value):
                what = "an endpoint" if _is_endpoint(key) else "a secret reference"
                problems.append(
                    f"services.{name}.{key}: {what} in the config; it comes from the "
                    f"host only (host file services.{name}.{key})"
                )
    from_host: set[tuple[str, str]] = set()
    for name, endpoints in sorted(host.items()):
        if name not in out:
            close = difflib.get_close_matches(name, list(out), n=1, cutoff=0.75)
            hint = f"; did you mean {close[0]!r}?" if close else ""
            given = sorted(k for k in run_only if k.split(".")[1] == name)
            if given:
                problems.append(
                    f"--host-set {', '.join(given)}: the machine declares no service "
                    f"{name!r} (declared: {sorted(out) or 'none'}){hint}"
                )
                continue
            warnings.append(
                f"host file services.{name}: not used, the machine declares no such "
                f"service (declared: {sorted(out) or 'none'}){hint}"
            )
            continue
        for key, value in (endpoints or {}).items():
            if key in out[name] and out[name][key] not in (None, value):
                problems.append(
                    f"services.{name}.{key}: set by both the machine and the host file"
                )
            out[name][key] = value
            from_host.add((name, key))
    return out, from_host


_AGENT_KEY_PREFIX: Final = f"services.{CAMERA_AGENTS}."


def _origin(key: str, set_values: Mapping[str, str]) -> str:
    return HOST_SET_ORIGIN if key in set_values else HOST_FILE_ORIGIN


def _camera_agents(
    devices: Mapping[str, Any],
    block: Mapping[str, Any],
    paths: Mapping[str, str],
    set_values: Mapping[str, str],
    problems: list[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per camera device and group, the agents the group names (the keys of
    ``agents`` in its inlined config file) with this host's address.

    ``block`` is the host file's ``services.camera_agents`` (``--host-set``
    applied). A named agent without an address, or a ``--host-set`` address for an
    agent no group names, is a problem.
    """
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for d_name, device in sorted(devices.items()):
        if not isinstance(device, Mapping) or device.get("type") != "cameras":
            continue
        for group in device.get("groups") or []:
            config = (group.get("settings") or {}).get("config")
            content = config.get("content") if isinstance(config, Mapping) else None
            named = content.get("agents") if isinstance(content, Mapping) else None
            if not isinstance(named, Mapping):
                continue
            agents: dict[str, Any] = {}
            for agent in named:
                entry = block.get(agent) if agent != CAMERA_AGENTS_TOKEN else None
                url = entry.get("url") if isinstance(entry, Mapping) else None
                if not url:
                    problems.append(
                        f"camera agent {agent!r} (devices.{d_name}, group "
                        f"{group.get('name')}) has no address on this host; add "
                        f"{_AGENT_KEY_PREFIX}{agent}.url to the host file"
                    )
                    continue
                where = f"{_AGENT_KEY_PREFIX}{agent}.url"
                agents[str(agent)] = {
                    "url": _expand(url, paths, where, problems, host=True)
                }
            out.setdefault(d_name, {})[str(group.get("name"))] = agents
    used = {a for groups in out.values() for agents in groups.values() for a in agents}
    for key in sorted(set_values):
        if key.startswith(_AGENT_KEY_PREFIX) and key.split(".")[2] not in used:
            problems.append(
                f"--host-set {key}: no camera group of the run names agent "
                f"{key.split('.')[2]!r} (named: {sorted(used) or 'none'})"
            )
    return out


def _is_endpoint(key: str) -> bool:
    return key == "url" or key.endswith("_url")


def _is_secret_ref(value: Any) -> bool:
    from msw_plugin_api.secrets import secret_ref_name

    return secret_ref_name(value) is not None


def _has_secret_ref(value: Any) -> bool:
    if _is_secret_ref(value):
        return True
    if isinstance(value, Mapping):
        return any(_has_secret_ref(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_has_secret_ref(v) for v in value)
    return False


def _expand_paths(paths: Mapping[str, str], problems: list[str]) -> dict[str, str]:
    from msw_plugin_api.interpolate import InterpolationError, interpolate

    out = {}
    for name, value in paths.items():
        try:
            out[name] = interpolate(value, paths)
        except InterpolationError as exc:
            problems.append(f"host file paths.{name}: {exc}")
    return out


def _expand(
    value: Any,
    paths: Mapping[str, str],
    where: str,
    problems: list[str],
    *,
    host: bool = False,
):
    """``value`` with ``${paths.<name>}`` expanded; ``${env:...}`` is refused unless
    the value is the host file's own (``host``)."""
    from msw_plugin_api.interpolate import InterpolationError, interpolate

    if isinstance(value, str):
        if "$" not in value:
            return value
        if not host and any(
            (m.group(1) or "").startswith("env:")
            for m in _INTERPOLATION.finditer(value)
        ):
            problems.append(
                f"{where}: ${{env:...}} is not taken in the config, only "
                "${paths.<name>}; a value that differs per host belongs in the host "
                "file's paths"
            )
            return value
        try:
            return interpolate(value, paths)
        except InterpolationError as exc:
            problems.append(f"{where}: {exc}")
            return value
    if isinstance(value, Mapping):
        return {
            k: _expand(v, paths, f"{where}.{k}", problems, host=host)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [
            _expand(v, paths, f"{where}.{i}", problems, host=host)
            for i, v in enumerate(value)
        ]
    return value


def _ports(
    uses: Mapping[str, str],
    devices: dict[str, Any],
    machine_os: str | None,
    simulate: bool,
    problems: list[str],
    warnings: list[str],
) -> dict[str, str]:
    ports: dict[str, str] = {}
    for role, name in sorted(uses.items()):
        device = devices.get(name)
        if not isinstance(device, dict) or device.get("type") not in SERIAL_TYPES:
            continue
        if device.get("port"):
            from murineshiftwork.logic.config.models import _BARE_TTY_RE

            port = device["port"]
            ports[role] = f"/dev/{port}" if _BARE_TTY_RE.fullmatch(port) else port
            continue
        by_path = device.get("port_by_path")
        if not by_path:
            problems.append(f"devices.{name}: the {role} has no port or port_by_path")
            continue
        link = Path(BY_PATH + by_path)
        if machine_os == "windows":
            problems.append(f"devices.{name}: port_by_path on a Windows machine")
        elif link.exists():
            ports[role] = str(link.resolve())
        elif simulate:
            ports[role] = BY_PATH + by_path
            warnings.append(
                f"devices.{name}: {BY_PATH}{by_path} does not exist (simulated run)"
            )
        else:
            problems.append(
                f"devices.{name}: {BY_PATH}{by_path} does not exist; is the {role} plugged in?"
            )
    return ports


def _secrets(
    sections: dict[str, Any], problems: list[str], host: Any = None
) -> tuple[dict[str, str], dict[str, Any]]:
    """Fill the secrets of ``sections`` from ``host`` (the host file the run was
    bound with, not whichever file the default lookup finds)."""
    from msw_plugin_api.host import HostConfigError
    from msw_plugin_api.secrets import SecretError, fill_secrets, resolve_secret

    of_host = secret_host_kw(host)
    try:
        filled = fill_secrets(sections, **of_host)
    except (SecretError, HostConfigError) as exc:
        problems.append(str(exc))
        return {}, {}
    for missing in filled.missing:
        problems.append(f"secret {missing.name} at {missing.pointer}: {missing.reason}")
    names = sorted(_secret_names(sections) - {m.name for m in filled.missing})
    sources: dict[str, str] = {}
    for name in names:
        with suppress(SecretError):
            sources[name] = resolve_secret(name, **of_host).source
    return sources, filled.config or {}


def secret_host_kw(host: Any) -> dict[str, Any]:
    """``{"host": host}`` for the plugin API's secret lookup, so secrets resolve
    against the host file the command loaded; empty (the default host lookup)
    with an msw-plugin-api older than 0.7.0a5, whose lookup takes no host."""
    import inspect

    from msw_plugin_api.secrets import fill_secrets

    if host is None or "host" not in inspect.signature(fill_secrets).parameters:
        return {}
    return {"host": host}


def _secret_parts(
    sections: Mapping[str, Any], parts: Collection[str]
) -> dict[str, Any]:
    """The parts of ``sections`` named in ``parts`` (``section`` or
    ``section.entry``), in the same shape."""
    out: dict[str, Any] = {}
    for part in _expand_parts(sections, parts):
        section, _, entry = part.partition(".")
        if section not in sections:
            continue
        if not entry:
            out[section] = sections[section]
        elif isinstance(sections[section], Mapping) and entry in sections[section]:
            out.setdefault(section, {})[entry] = sections[section][entry]
    return out


def _expand_parts(sections: Mapping[str, Any], parts: Collection[str]) -> list[str]:
    """``parts`` with ``cameras`` replaced by the camera devices and agents."""
    out = [p for p in parts if p != SECRETS_OF_CAMERAS]
    if SECRETS_OF_CAMERAS in parts:
        out.append(CAMERA_AGENTS)
        out += [
            f"devices.{name}"
            for name, device in (sections.get("devices") or {}).items()
            if isinstance(device, Mapping) and device.get("type") == "cameras"
        ]
    return out


def _secret_names(value: Any) -> set[str]:
    from msw_plugin_api.secrets import secret_ref_name

    name = secret_ref_name(value)
    if name is not None:
        return {name}
    if isinstance(value, Mapping):
        return set().union(*(_secret_names(v) for v in value.values()))
    if isinstance(value, list | tuple):
        return set().union(*(_secret_names(v) for v in value))
    return set()


def _valves(
    box: Mapping[str, Any],
    settings: Mapping[str, Any],
    now: datetime | None,
    problems: list[str],
    warnings: list[str],
) -> dict[int, ValveFit]:
    from murineshiftwork.logic.calibration.stored_fit import s_for_ul_function

    policy = settings.get("calibration_policy") or {}
    stale_days = policy.get("stale_days")
    now = now or datetime.now(UTC)
    out: dict[int, ValveFit] = {}
    for number, valve in sorted((box.get("valves") or {}).items(), key=_int_key):
        cal = (valve or {}).get("calibration")
        if not cal:
            continue
        model = (cal.get("fit") or {}).get("model") or "exponential"
        try:
            s_for_ul, stored = s_for_ul_function(cal)
            s_for_ul(VALVE_SAMPLE_UL[0])
        except ValueError as exc:  # StoredFitError, or points that do not fit
            problems.append(f"valve {number}: {exc}")
            continue
        if not stored:
            warnings.append(f"valve {number}: no stored fit; fitted the points at bind")
        measured = _aware(cal.get("measured_at"))
        age = (now - measured).days if measured else None
        stale = bool(stale_days and age is not None and age > stale_days)
        if stale:
            warnings.append(
                f"valve {number}: calibration is {age} days old (stale after "
                f"{stale_days}); recalibrate before data collection"
            )
        out[int(number)] = ValveFit(
            number=int(number),
            fit_model=model,
            measured_at=measured.isoformat() if measured else "",
            age_days=age,
            stale=stale,
            stored=stored,
            s_for_ul=s_for_ul,
        )
    return out


def undeclared_valves(run: Any) -> list[str]:
    """One line per procedure valve list of ``run`` (``settings.procedures.<p>.
    valves``) that names a valve its box does not declare, naming the valves, the
    box, the machine and where the list came from (the preset, ``-ts`` or the file).
    """
    from murineshiftwork.config.frozen import thaw

    settings = thaw(run.settings) or {}
    box_name = (run.uses or {}).get("box")
    box = (thaw(run.boxes) or {}).get(box_name) or {} if box_name else {}
    declared = sorted(_number(n) for n in (box.get("valves") or {}))
    out = []
    for name, block in sorted((settings.get("procedures") or {}).items()):
        valves = (block or {}).get("valves") if isinstance(block, Mapping) else None
        if not isinstance(valves, list | tuple):
            continue
        missing = list(dict.fromkeys(v for v in valves if _number(v) not in declared))
        if not missing:
            continue
        where = f"box {box_name} of {run.machine.name}" if box_name else "no box"
        out.append(
            f"{name} valves {missing} are not on {where} "
            f"({_valves_source(run, name)}); the box declares {declared}"
        )
    return out


def _number(value: Any) -> Any:
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _valves_source(run: Any, procedure: str) -> str:
    """Where a procedure's valve list came from, for the operator."""
    source = (run.provenance or {}).get(f"/settings/procedures/{procedure}/valves")
    if source is None:
        return "unknown source"
    origin = str(getattr(source, "origin", "") or "")
    if getattr(source, "level", "") == "preset":
        preset = getattr(run.procedure, "preset", None)
        return f"preset {preset}" if preset else f"a preset in {origin}"
    if origin.startswith("cli:"):
        return "-ts"
    return origin or str(getattr(source, "level", "") or "unknown source")


def _compares_substance(run: Any) -> bool:
    """Whether a run's ports are compared with their valve calibrations' substance:
    a task run, not a calibration task, a procedure or a setup check run."""
    task = getattr(run.task, "name", None) if run.task else None
    return bool(task) and not str(task).startswith(CALIBRATION_TASK_PREFIX)


def _substances(box: Mapping[str, Any]) -> list[str]:
    """One line per liquid-reward port whose substance is not the one its valve was
    calibrated with (a calibration is a volume per open time of that liquid)."""
    out = []
    valves = {str(n): v for n, v in (box.get("valves") or {}).items()}
    for number, port in sorted((box.get("ports") or {}).items(), key=_int_key):
        reward = (port or {}).get("reward") or {}
        if reward.get("modality") != "liquid" or not reward.get("substance"):
            continue
        cal = (valves.get(str(number)) or {}).get("calibration") or {}
        if cal.get("substance") and cal["substance"] != reward["substance"]:
            out.append(
                f"port {number}: rewards {reward['substance']!r}, but valve "
                f"{number} was calibrated with {cal['substance']!r}; the volumes "
                "follow that calibration"
            )
    return out


def _int_key(item: tuple[Any, Any]) -> int:
    return int(item[0])


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        moment = datetime.fromisoformat(value)
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _stage(
    uses: Mapping[str, str], devices: Mapping[str, Any], problems: list[str]
) -> dict[str, Any] | None:
    name = uses.get("stage")
    if name is None:
        return None
    from murineshiftwork.cli.evaluate import _stage_device_to_controller_config
    from murineshiftwork.logic.config.models import StageTowerDevice

    device = devices.get(name) or {}
    fields = {k: v for k, v in device.items() if k in StageTowerDevice.model_fields}
    try:
        return _stage_device_to_controller_config(StageTowerDevice(**fields))
    except Exception as exc:  # noqa: BLE001 - reported with the device name
        problems.append(f"devices.{name}: not a stage controller config: {exc}")
        return None


def _host_name() -> str:
    return socket.gethostname()


__all__ = [
    "CAMERA_AGENTS",
    "HOST_FILE_ORIGIN",
    "HOST_SET_ORIGIN",
    "SECRETS_OF_CAMERAS",
    "BindError",
    "BoundRun",
    "HostSetError",
    "ValveFit",
    "apply_host_set",
    "bind",
    "parse_host_set",
    "undeclared_valves",
]
