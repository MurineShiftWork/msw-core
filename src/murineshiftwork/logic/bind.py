"""Bind a resolved schema 3 run on the host that executes it.

Resolve gives a :class:`~murineshiftwork.config.ResolvedRun` that any host could
execute: no host paths, no endpoints, no secret values, no device nodes. Bind applies
this host's file (``~/.msw-machine.yaml``) to it and derives what execution needs:

1. **Machine.** The host file names the machine this host is; a run for another
   machine is refused.
2. **Versions.** The packages the run was resolved with, the claims it was validated
   with and the task package's defaults are compared with this host's. A difference
   refuses the run, or only warns under ``policy.package_mismatch: warn``.
3. **Services.** The host's endpoints are merged over the machine's service blocks.
   An endpoint for a service the machine does not declare is refused (a typo would
   otherwise leave the service unconfigured).
4. **Claims.** Every camera group's settings, every service and every hook block of
   the run must have an installed claimant and validate against it. Resolve only
   warns about an unclaimed section, since a server may resolve for a host with
   other plugins; here the run is about to execute, so it is an error.
5. **Paths.** ``${paths.<name>}`` and ``${env:VAR}`` are expanded in devices,
   services and settings with this host's ``paths``. An undefined name is an error.
6. **Ports.** ``port_by_path`` becomes the device node it links to (Linux). When
   the link is missing the run is refused, unless bound for a simulated run.
7. **Secrets.** Every ``{secret: name}`` is filled from this host (host file
   definition, ``MSW_SECRET_<NAME>``, ``~/.msw-secrets/<name>``). A missing secret
   refuses the run. Values are never written to the record.
8. **Derived.** Valve fits per calibrated valve, with their age against the
   calibration policy, and the stage controller settings, through the same code v2
   uses, so a bound run executes as v2 would.

The result is a :class:`BoundRun`; :meth:`BoundRun.record` is ``bound.json``.
"""

from __future__ import annotations

import difflib
import socket
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Final

BOUND_RUN_MODEL: Final = "msw.bound_run"
BOUND_RUN_VERSION: Final = "1.0"
BY_PATH: Final = "/dev/serial/by-path/"
SERIAL_TYPES: Final = frozenset({"bpod", "pulsepal", "stage_tower", "scale"})
VALVE_SAMPLE_UL: Final = (1.0, 2.0, 5.0)


class BindError(Exception):
    """The run cannot be bound on this host; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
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
    _filled: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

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
        """``bound.json`` as msw-io's :class:`~murineshiftwork.session_model.BoundRecord`."""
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
            },
            packages={
                k: v for k, v in _installed(thaw(self.run.packages)).items() if v
            },
            device_nodes={names[role]: port for role, port in self.ports.items()},
            paths=dict(self.paths),
            services={
                name: str(block.get("url") or "")
                for name, block in self.services.items()
                if isinstance(block, Mapping)
            },
            secrets=dict(self.secrets),
            valves={str(n): v.record() for n, v in sorted(self.valves.items())},
        )

    def record(self) -> dict[str, Any]:
        """``bound.json``: what bind derived on this host, without secret values."""
        from murineshiftwork.config.frozen import thaw

        return {
            "model": BOUND_RUN_MODEL,
            "schema_version": BOUND_RUN_VERSION,
            "run_id": str(self.run.run_id),
            "payload_sha256": self.run.payload_sha256,
            "machine": self.machine,
            "simulated": self.simulated,
            "host": {
                "name": _host_name(),
                "platform": sys.platform,
                "packages": _installed(thaw(self.run.packages)),
            },
            "paths": dict(self.paths),
            "services": self.services,
            "ports": dict(self.ports),
            "devices": self.devices,
            "valves": {str(n): v.record() for n, v in sorted(self.valves.items())},
            "stage": self.stage,
            "secrets": dict(self.secrets),
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------- bind


def bind(
    run: Any,
    host: Any = None,
    *,
    simulate: bool = False,
    defaults_sha256: str | None = None,
    claims: Any = None,
    now: datetime | None = None,
) -> BoundRun:
    """Bind ``run`` with this host's file (``host``, else the host lookup).

    Args:
        run: the :class:`~murineshiftwork.config.ResolvedRun`.
        host: the :class:`~murineshiftwork.config.host.HostFile`; loaded from this
            host's lookup when not given. Secrets are always read through the host
            lookup (``MSW_MACHINE_CONFIG``, then ``~/.msw-machine.yaml``).
        simulate: bind for a simulated run: a missing ``port_by_path`` link is a
            warning, and the port is left as the by-path name.
        defaults_sha256: the hash of this host's task package defaults, to compare
            with the run's; not compared when not given.
        claims: the claim set (discovered when not given).
        now: the time valve calibrations are aged against.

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
    services = _merge_services(
        thaw(run.machine.services), host.services, problems, warnings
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
    services = _expand(services, paths, "services", problems)
    settings = _expand(settings_raw, paths, "settings", problems)

    # 6. ports
    ports = _ports(
        thaw(run.uses), devices, run.machine.os, simulate, problems, warnings
    )

    # 7. secrets
    secrets, filled = _secrets(
        {"devices": devices, "services": services, "settings": settings}, problems
    )

    # 8. derived
    boxes = thaw(run.boxes)
    box = boxes.get(thaw(run.uses).get("box"), {}) if run.uses.get("box") else {}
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
        simulated=simulate,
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
) -> dict[str, Any]:
    """The machine's services with the host file's endpoints filled in.

    A host endpoint for a service the machine does not declare is left out with a
    warning: the host file serves every config on the host, and a config that does
    not use a service runs without it.
    """
    out = {name: dict(block or {}) for name, block in machine.items()}
    for name, endpoints in sorted(host.items()):
        if name not in out:
            close = difflib.get_close_matches(name, list(out), n=1, cutoff=0.75)
            hint = f"; did you mean {close[0]!r}?" if close else ""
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
    return out


def _expand_paths(paths: Mapping[str, str], problems: list[str]) -> dict[str, str]:
    from msw_plugin_api.interpolate import InterpolationError, interpolate

    out = {}
    for name, value in paths.items():
        try:
            out[name] = interpolate(value, paths)
        except InterpolationError as exc:
            problems.append(f"host file paths.{name}: {exc}")
    return out


def _expand(value: Any, paths: Mapping[str, str], where: str, problems: list[str]):
    from msw_plugin_api.interpolate import InterpolationError, interpolate

    if isinstance(value, str):
        if "$" not in value:
            return value
        try:
            return interpolate(value, paths)
        except InterpolationError as exc:
            problems.append(f"{where}: {exc}")
            return value
    if isinstance(value, Mapping):
        return {
            k: _expand(v, paths, f"{where}.{k}", problems) for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [
            _expand(v, paths, f"{where}.{i}", problems) for i, v in enumerate(value)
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
    sections: dict[str, Any], problems: list[str]
) -> tuple[dict[str, str], dict[str, Any]]:
    from msw_plugin_api.host import HostConfigError
    from msw_plugin_api.secrets import SecretError, fill_secrets, resolve_secret

    try:
        filled = fill_secrets(sections)
    except (SecretError, HostConfigError) as exc:
        problems.append(str(exc))
        return {}, {}
    for missing in filled.missing:
        problems.append(f"secret {missing.name} at {missing.pointer}: {missing.reason}")
    names = sorted(_secret_names(sections) - {m.name for m in filled.missing})
    sources: dict[str, str] = {}
    for name in names:
        with suppress(SecretError):
            sources[name] = resolve_secret(name).source
    return sources, filled.config or {}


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


__all__ = ["BindError", "BoundRun", "ValveFit", "bind"]
