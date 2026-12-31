"""``msw doctor``: one report on whether this install and host can run, and, for a
setup, whether its hardware answers.

Checks, in order, each ``ok``, ``warn``, ``fail`` or ``skip``:

1. ``python``: interpreter and platform.
2. ``packages``: msw-core's version and every distribution registering an
   ``msw.*`` entry point.
3. ``entry points``: every ``msw.*`` entry point loads (a plugin that fails to
   import is invisible to a run until the run needs it).
4. ``task extras``: for each distribution that registers tasks, its optional
   extras (``qt``, ``rce``, ...) whose packages are not installed; a task using one
   aborts at start. Development extras (``dev``, ``docs``, ``test``) are left out.
5. ``host file``: ``MSW_MACHINE_CONFIG``, else ``~/.msw-machine.yaml``, read and
   valid, and the machine it names.
6. ``config``: the schema 3 config as ``msw run`` reads it (``-cd`` or the host
   file's ``paths.config``, ``-f``) loads; it names the config schema version
   (``3.<minor>``, the highest any file declares).
7. ``machine``: the host's machine is in the config (and is the setup's).
   ``namespace``: the namespace the setup's runs use (the setup's, else its
   machine's), or without ``--setup`` the one the host's machine names, and where
   it is named; a run naming none is refused, so none fails.
8. ``secrets``: every ``{secret: <name>}`` the host file and the machine reference
   is defined on this host (host file, environment, or the secrets dir); a secret
   the host file defines and nothing references warns.
9. ``open ephys``: msw-open-ephys is installed when the machine declares
   ``services.openephys`` (bind refuses such a run without it).
10. With ``--setup`` (unless ``--skip-hardware``): ``msw hardware check`` of the
    setup, one line per check, and ``cameras``: ``msw cameras check`` of the setup
    (backends preflighted, nothing recorded).

Exit codes: 0 no check failed, 1 a check failed, 2 the config or the setup is not
found (the report is still printed).
"""

from __future__ import annotations

import contextlib
import io
import json
import platform
import re
import sys
from importlib.metadata import PackageNotFoundError, entry_points, version
from typing import Any

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"

#: extras of a task distribution that a rig never needs
DEV_EXTRAS = frozenset({"dev", "docs", "doc", "test", "tests", "lint", "full"})
OPEN_EPHYS_DIST = "msw-open-ephys"

#: a hardware check result as a doctor status
_FROM_PRECHECK = {"ok": OK, "warn": WARN, "fail": FAIL, "simulated": OK, "skip": SKIP}


def _check(name: str, status: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "message": message, **extra}


def _line(exc: BaseException) -> str:
    return str(exc).strip().replace("\n", "; ")


def check_python() -> dict[str, Any]:
    return _check(
        "python",
        OK,
        f"{platform.python_version()} ({sys.executable}) on {platform.platform()}",
    )


def _msw_entry_points() -> list[Any]:
    return [ep for ep in entry_points() if ep.group.startswith("msw.")]


def check_packages() -> dict[str, Any]:
    """msw-core plus every distribution registering an ``msw.*`` entry point."""
    try:
        core = version("msw-core")
    except PackageNotFoundError:
        core = ""
    plugins: dict[str, dict[str, Any]] = {}
    for ep in _msw_entry_points():
        dist = getattr(ep, "dist", None)
        name = dist.metadata["Name"] if dist is not None else f"? ({ep.value})"
        entry = plugins.setdefault(
            name,
            {"version": dist.version if dist is not None else "", "groups": set()},
        )
        entry["groups"].add(ep.group)
    plugins.pop("msw-core", None)
    listed = {
        n: {"version": p["version"], "groups": sorted(p["groups"])}
        for n, p in sorted(plugins.items())
    }
    text = ", ".join(f"{n} {p['version']}" for n, p in listed.items()) or "none"
    return _check(
        "packages",
        OK if core else WARN,
        f"msw-core {core or 'not installed as a distribution'}; plugins: {text}",
        msw_core=core,
        plugins=listed,
    )


def check_entry_points() -> dict[str, Any]:
    """Every ``msw.*`` entry point loads."""
    eps = _msw_entry_points()
    broken = []
    for ep in eps:
        try:
            ep.load()
        except Exception as exc:  # noqa: BLE001 - any import failure is the finding
            broken.append(f"{ep.group}:{ep.name} ({type(exc).__name__}: {exc})")
    if broken:
        return _check(
            "entry points",
            FAIL,
            f"{len(broken)}/{len(eps)} do not load: " + "; ".join(broken),
        )
    return _check("entry points", OK, f"{len(eps)} load")


_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_EXTRA_MARKER = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")


def _extra_requirements(requires: list[str]) -> dict[str, list[str]]:
    """Distribution names per extra, from a distribution's ``Requires-Dist``."""
    out: dict[str, list[str]] = {}
    for line in requires:
        requirement, _, marker = line.partition(";")
        name = _REQUIREMENT_NAME.match(requirement)
        for extra in _EXTRA_MARKER.findall(marker):
            if name:
                out.setdefault(extra, []).append(name.group(1))
    return out


def _installed(name: str) -> bool:
    try:
        version(name)
    except PackageNotFoundError:
        return False
    return True


def check_task_extras() -> dict[str, Any]:
    """The extras of each task distribution whose packages are not installed."""
    dists: dict[str, Any] = {}
    for ep in entry_points(group="msw.tasks"):
        dist = getattr(ep, "dist", None)
        if dist is not None:
            dists[dist.metadata["Name"]] = dist
    if not dists:
        return _check("task extras", WARN, "no task package installed")
    gaps: list[str] = []
    for name, dist in sorted(dists.items()):
        by_extra = _extra_requirements(list(dist.requires or []))
        for extra in dist.metadata.get_all("Provides-Extra") or []:
            if extra in DEV_EXTRAS:
                continue
            missing = sorted(n for n in by_extra.get(extra, []) if not _installed(n))
            if missing:
                gaps.append(f"{name}[{extra}]: {', '.join(missing)} not installed")
    if gaps:
        return _check("task extras", WARN, "; ".join(gaps))
    return _check(
        "task extras", OK, f"every extra installed: {', '.join(sorted(dists))}"
    )


def check_host_file() -> tuple[Any, dict[str, Any]]:
    """The host file (None when it cannot be read) and its check."""
    from msw_plugin_api.host import HostConfigError, host_config_path
    from murineshiftwork.config.host import HostFileError, load_host_file

    try:
        where = str(host_config_path().path)
        host = load_host_file()
    except (HostFileError, HostConfigError, ValueError) as exc:
        return None, _check("host file", FAIL, _line(exc))
    return host, _check("host file", OK, f"{where}: machine {host.machine}")


def check_config(config: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The loaded config (None when it does not load) and its check."""
    from murineshiftwork.config import ConfigError

    from murineshiftwork.logic.config_source import ConfigSourceError, config_source
    from murineshiftwork.logic.run_v3 import RunV3Error, V3Config

    try:
        source = config_source(
            config.get("config_dir") or "",
            config.get("files") or [],
            need_aliases=False,
        )
        v3 = V3Config.from_source(source)
    except (ConfigSourceError, RunV3Error, ConfigError, OSError) as exc:
        return None, _check("config", FAIL, _line(exc))
    doc = v3.bridge.document
    where = f"{source.root} ({source.root_from})" if source.root else "-f files"
    if source.files:
        where += f" + {len(source.files)} -f file(s)"
    aliases = "" if source.aliases else "; no alias table (a run needs one)"
    return v3, _check(
        "config",
        WARN if aliases else OK,
        f"{where}: schema {v3.bridge.loaded.schema_version}, "
        f"{len(doc.machines)} machine(s), {len(doc.setups)} setup(s), "
        f"{len(doc.subjects)} subject(s){aliases}",
    )


def check_machine(v3: Any, host: Any, setup: str) -> dict[str, Any]:
    doc = v3.bridge.document
    if setup:
        if setup not in doc.setups:
            return _check("machine", FAIL, f"no setup {setup!r} in the config")
        machine = doc.setups[setup].machine
        if machine != host.machine:
            return _check(
                "machine",
                FAIL,
                f"setup {setup!r} is on machine {machine!r}; this host is "
                f"{host.machine!r} (host file)",
            )
    if host.machine not in doc.machines:
        return _check(
            "machine", FAIL, f"the host's machine {host.machine!r} is not in the config"
        )
    return _check("machine", OK, f"{host.machine} is in the config")


def check_namespace(v3: Any, host: Any, setup: str) -> dict[str, Any]:
    """The namespace a run of ``setup`` uses, or the host machine's own."""
    from murineshiftwork.config import ConfigError
    from murineshiftwork.config.layered_resolve import owner_namespace

    doc = v3.bridge.document
    try:
        if setup and setup in doc.setups:
            choice = v3.namespace(setup)
        elif not setup and host.machine in doc.machines:
            choice = owner_namespace(
                v3.bridge.loaded,
                "machines",
                host.machine,
                load_reference=v3.bridge.load_reference,
            )
            if choice is None:
                return _check(
                    "namespace",
                    WARN,
                    f"machine {host.machine!r} names no namespace; a setup must "
                    "(setups.<s>.namespace)",
                )
        else:
            return _check("namespace", SKIP, "no setup or machine to read it from")
    except ConfigError as exc:
        return _check("namespace", FAIL, _line(exc))
    return _check("namespace", OK, choice.describe())


def _secret_names(value: Any) -> set[str]:
    from msw_plugin_api.secrets import secret_ref_name

    name = secret_ref_name(value)
    if name is not None:
        return {name}
    if isinstance(value, dict):
        return set().union(*(_secret_names(v) for v in value.values()))
    if isinstance(value, list | tuple):
        return set().union(*(_secret_names(v) for v in value))
    return set()


def check_secrets(host: Any, machine: Any) -> dict[str, Any]:
    """Every secret the host file and the machine reference is defined here."""
    from msw_plugin_api.host import HostConfigError
    from msw_plugin_api.secrets import SecretError, resolve_secret

    from murineshiftwork.logic.bind import secret_host_kw

    referenced = _secret_names(dict(host.services))
    if machine is not None:
        referenced |= _secret_names(machine.model_dump(mode="python"))
    found, missing = [], []
    for name in sorted(referenced):
        try:
            source = resolve_secret(name, **secret_host_kw(host)).source
            found.append(f"{name} ({source})")
        except (SecretError, HostConfigError) as exc:
            missing.append(_line(exc))
    unused = sorted(set(host.secrets) - referenced)
    if missing:
        return _check("secrets", FAIL, "; ".join(missing))
    note = f"; defined, not referenced: {', '.join(unused)}" if unused else ""
    text = ", ".join(found) if found else "none referenced"
    return _check("secrets", WARN if unused else OK, text + note)


def check_open_ephys(machine: Any) -> dict[str, Any]:
    if machine is None or "openephys" not in (machine.services or {}):
        return _check("open ephys", SKIP, "the machine declares no openephys service")
    try:
        found = version(OPEN_EPHYS_DIST)
    except PackageNotFoundError:
        return _check(
            "open ephys",
            FAIL,
            f"the machine declares services.openephys; {OPEN_EPHYS_DIST} is not "
            "installed",
        )
    return _check("open ephys", OK, f"{OPEN_EPHYS_DIST} {found}")


def check_hardware(setup: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """``msw hardware check`` of the setup, one doctor line per check."""
    from murineshiftwork.cli.hardware import HardwareCheckConfigError, check_setup

    try:
        report = check_setup(setup, config=config)
    except HardwareCheckConfigError as exc:
        return [_check("hardware", FAIL, _line(exc))]
    return [
        _check(
            f"hardware: {r.device}",
            _FROM_PRECHECK.get(r.result, FAIL),
            f"{r.check}: {r.result}" + (f" ({r.detail})" if r.detail else ""),
        )
        for r in report.results
    ]


def check_cameras(setup: str, config: dict[str, Any]) -> dict[str, Any]:
    """``msw cameras check`` of the setup."""
    from murineshiftwork.cli.cameras import check_cameras as cameras_check

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cameras_check(setup, as_json=True, config=config)
    try:
        out = json.loads(buf.getvalue())
    except ValueError:
        out = {}
    if "error" in out:
        return _check("cameras", FAIL, out["error"])
    units = [(g["name"], u) for g in out.get("groups", []) for u in g["units"]]
    if not units:
        return _check("cameras", OK, "no camera groups")
    bad = [
        f"{g}/{u['name']}: {u['state']}" + (f" ({u['error']})" if u["error"] else "")
        for g, u in units
        if not u["ok"]
    ]
    ready = len(units) - len(bad)
    message = f"{ready}/{len(units)} camera(s) ready"
    if bad:
        message += ": " + "; ".join(bad)
    return _check("cameras", OK if code == 0 else FAIL, message)


def run_checks(
    setup: str = "",
    config: dict[str, Any] | None = None,
    skip_hardware: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Every check in order, and whether the config (and the setup) was found."""
    config = config or {}
    checks = [
        check_python(),
        check_packages(),
        check_entry_points(),
        check_task_extras(),
    ]
    host, host_check = check_host_file()
    checks.append(host_check)
    v3, config_check = check_config(config)
    checks.append(config_check)
    machine = None
    if v3 is not None and host is not None:
        checks.append(check_machine(v3, host, setup))
        checks.append(check_namespace(v3, host, setup))
        doc = v3.bridge.document
        name = doc.setups[setup].machine if setup in doc.setups else host.machine
        machine = doc.machines.get(name)
    if host is not None:
        checks.append(check_secrets(host, machine))
    checks.append(check_open_ephys(machine))
    found = v3 is not None and (not setup or setup in v3.bridge.document.setups)
    if not setup:
        return checks, found
    hardware = ("hardware", "cameras")
    if skip_hardware:
        return checks + [_check(n, SKIP, "--skip-hardware") for n in hardware], found
    if not found or host is None:
        reason = "no host file" if host is None else "setup not found"
        if v3 is None:
            reason = "no config"
        return checks + [_check(n, SKIP, reason) for n in hardware], found
    checks += check_hardware(setup, config)
    checks.append(check_cameras(setup, config))
    return checks, found


def doctor(
    setup: str = "",
    config: dict[str, Any] | None = None,
    skip_hardware: bool = False,
    as_json: bool = False,
) -> int:
    """Run the checks and print the report. Returns the exit code."""
    checks, found = run_checks(setup, config, skip_hardware)
    failed = any(c["status"] == FAIL for c in checks)
    if as_json:
        print(
            json.dumps(
                {"setup": setup or None, "ok": not failed, "checks": checks},
                indent=2,
                default=str,
            )
        )
    else:
        width = max(len(c["name"]) for c in checks)
        for c in checks:
            print(f"{c['status']:<4}  {c['name']:<{width}}  {c['message']}")
        counts = {s: sum(c["status"] == s for c in checks) for s in (FAIL, WARN)}
        what = f"setup {setup!r}" if setup else "this host"
        print(f"{what}: {counts[FAIL]} fail, {counts[WARN]} warn")
    if not found:
        return EXIT_USAGE
    return EXIT_FAILED if failed else EXIT_OK


def run_doctor(
    setup: str = "",
    config_dir: str = "",
    files: list[str] | None = None,
    host_set: list[str] | None = None,
    out_path: str = "",
    skip_hardware: bool = False,
    as_json: bool = False,
    **_: Any,
) -> None:
    """Handler for ``msw doctor``."""
    config = {
        "config_dir": config_dir,
        "files": files or [],
        "host_set": host_set or [],
        "out_path": out_path,
    }
    sys.exit(doctor(setup, config, skip_hardware, as_json))
