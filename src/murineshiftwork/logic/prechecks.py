"""Prechecks: every device and service a run needs, checked in parallel before it starts.

``msw run`` checks, once the run is bound and before anything is opened for the
session, what that run will use on this host; ``msw hardware check`` runs the same
checks for a setup without starting a run, and ``msw doctor`` runs it for a setup.

**What is checked** (:func:`plan_checks`), from the bound run:

- **Serial devices** (``bpod``, ``pulsepal``, ``scale``, ``stage``): a device the
  run opens (the task's ``required_devices``, default ``bpod``) is opened and
  closed once, without toggling DTR/RTS, as the old run-start preflight did; the
  run's own connect opens it next. A device of the setup the run does not open is
  only looked for (``/dev`` node present), never opened, so a port another process
  holds is not disturbed. Each port is checked once, whatever its roles.
- **Sound device**: when the task's settings turn sound on (``enable_sound``, or
  ``reward_sound.enabled``), and for a hardware check of a setup that uses a sound
  device, the output device is looked up as the run looks it up
  (:func:`~murineshiftwork.logic.sounds.resolve_output_device`: the named device,
  then the fallback device, then the default output); nothing is opened. A fallback
  warns naming the device the run will use; only a host with no output device
  fails.
- **Camera groups**: each group the run starts is configured by its backend (the
  file it needs, the settings it accepts; no camera is contacted), and each camera
  agent the group names is asked for its status (one GET of the agent API's
  ``agent/status``, with the host's token). Required under ``camera_failure:
  raise``; under ``continue`` a failure warns, as the run itself would go on.
- **Open Ephys**: one GET of ``/api/status``. Required when the run attaches
  (``--host openephys`` without ``--force-standalone``) and in a hardware check;
  otherwise it warns.
- **Other services with a URL** (labwatch, ...): a TCP connect to the address;
  optional, so an unreachable one warns. The push itself happens later, from a hook.
- **Data dir** (``paths.data`` or ``-o``): created, write-tested, and its free
  space read: below :data:`MIN_FREE_GB` is a failure, below :data:`WARN_FREE_GB` a
  warning.
- **Reward substance**: a port of a task run whose liquid is not its valve
  calibration's substance is an optional ``warn`` row, so ``run.json`` records it
  (:attr:`~murineshiftwork.logic.bind.BoundRun.substance_mismatches`); it never
  refuses the run.
- **Secrets**: each secret the run uses, with where it was found. Bind already
  refuses a run with a missing secret; the rows name the source.

**Simulated runs.** A simulated device, sound device, camera, host attach or
service passes as ``simulated`` and is not touched: no port, sound device, agent or
service is opened or asked (no Open Ephys status, no LabWatch connect), and the
run's hooks get no service, so nothing is pushed. ``--push`` opts a simulated run
into its services (other than Open Ephys): they are checked and the hooks reach
them. The data dir and the secrets are checked as for a real run.

**Running.** Every check starts at once in its own daemon thread; each has its own
timeout, and a check that does not answer in time fails with ``no answer within N
s``. Its thread is abandoned: being a daemon, a check that never returns neither
holds the other checks nor keeps msw from exiting. The result is one table
(device, check, result, time, detail) and :class:`PrecheckReport`, which
``run.json`` records as ``prechecks`` (outside the payload hash). A required
failure refuses the run in one line; ``--debug`` runs anyway, with a warning.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final

from murineshiftwork.logic.errors import RunRefusedError

logger = logging.getLogger(__name__)

OK: Final = "ok"
WARN: Final = "warn"
FAIL: Final = "fail"
SIMULATED: Final = "simulated"
SKIP: Final = "skip"

SERIAL_TIMEOUT_S: Final = 5.0
HTTP_TIMEOUT_S: Final = 3.0
TCP_TIMEOUT_S: Final = 3.0
SOUND_TIMEOUT_S: Final = 10.0
CAMERA_CONFIG_TIMEOUT_S: Final = 30.0
DATA_DIR_TIMEOUT_S: Final = 10.0

MIN_FREE_GB: Final = 1.0
"""Free space below this at the data dir refuses the run."""
WARN_FREE_GB: Final = 20.0
"""Free space below this at the data dir warns (a video session can fill it)."""

OE_DEFAULT_PORT: Final = 37497
OPEN_EPHYS: Final = "openephys"
DEFAULT_SOUND_DEVICE: Final = "XONAR SOUND CARD"  # sounds.FALLBACK_SOUND_DEVICE
"""The device tasks open when their settings name none (``StereoSound``'s)."""
RCE_API_PREFIX: Final = "/api/v1"

#: serial device roles the bound run carries ports for
SERIAL_ROLES: Final = ("bpod", "pulsepal", "scale", "stage")


class PrecheckError(RunRefusedError):
    """A required precheck failed; the run is refused (one line)."""


# ---------------------------------------------------------------------- model


@dataclass(frozen=True)
class Check:
    """One check to run: what it is about, how, and the function doing it.

    ``run`` returns ``(result, detail)`` with ``result`` one of ``ok``, ``fail``,
    ``skip`` or ``simulated``; an exception is a failure.
    """

    device: str
    check: str
    required: bool
    run: Callable[[], tuple[str, str]]
    timeout: float


@dataclass(frozen=True)
class CheckResult:
    device: str
    check: str
    result: str
    required: bool
    seconds: float
    detail: str = ""

    def record(self) -> dict[str, Any]:
        return {
            "device": self.device,
            "check": self.check,
            "result": self.result,
            "required": self.required,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
        }


@dataclass
class PrecheckReport:
    """The results of one set of prechecks, in plan order."""

    results: list[CheckResult]
    simulated: bool
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.result == FAIL]

    @property
    def warned(self) -> list[CheckResult]:
        return [r for r in self.results if r.result == WARN]

    @property
    def ok(self) -> bool:
        return not self.failed

    def record(self) -> dict[str, Any]:
        """``run.json``'s ``prechecks`` block."""
        return {
            "checked_at": self.checked_at.isoformat(),
            "simulated": self.simulated,
            "ok": self.ok,
            "checks": [r.record() for r in self.results],
        }

    def refusal(self) -> str:
        """The one line that refuses a run."""
        failed = "; ".join(
            f"{r.device} ({r.check}): {r.detail or r.result}" for r in self.failed
        )
        return f"prechecks failed: {failed}"


# ---------------------------------------------------------------------- plan


@dataclass(frozen=True)
class PrecheckPlan:
    """What a run (or a hardware check) needs on this host.

    Attributes:
        bound: the :class:`~murineshiftwork.logic.bind.BoundRun`.
        opened: serial roles the run opens; ``None`` opens all (a hardware check).
        camera_groups: the camera groups the run starts (v2 ``CameraGroup``, with
            the host's agents and token).
        camera_policy: ``raise`` or ``continue``.
        sound_device: the sound device the run opens; ``None`` for none.
        attach: ``True`` the run attaches to Open Ephys, ``False`` it does not,
            ``None`` a hardware check (an Open Ephys service is then required).
        data_dir: the run's data dir; empty for none.
        simulate: a simulated run.
        reach_services: a simulated run's services (LabWatch ...) are checked, as
            its hooks reach them (``--push``); otherwise listed as not contacted.
    """

    bound: Any
    opened: frozenset[str] | None = None
    camera_groups: Sequence[Any] = ()
    camera_policy: str = "raise"
    sound_device: str | None = None
    attach: bool | None = None
    data_dir: str = ""
    simulate: bool = False
    reach_services: bool = True


def sound_device(settings: Mapping[str, Any], bound: Any = None) -> str | None:
    """The sound device a run of these (v2) task settings opens, or None.

    The task packages turn sound on with ``enable_sound`` or with a
    ``reward_sound`` block (``enabled``, ``device``). Without a device in the
    settings it is the setup's sound device (``bound``), else the default one.
    """
    reward = settings.get("reward_sound")
    if isinstance(reward, Mapping) and reward.get("enabled"):
        return str(reward.get("device") or setup_sound_device(bound))
    if settings.get("enable_sound"):
        return str(settings.get("sound_device") or setup_sound_device(bound))
    return None


def setup_sound_device(bound: Any) -> str:
    """The device name of the setup's sound entity (``uses.sound``), else
    :data:`DEFAULT_SOUND_DEVICE`."""
    if bound is None:
        return DEFAULT_SOUND_DEVICE
    name = (getattr(bound.run, "uses", None) or {}).get("sound")
    device = (bound.devices or {}).get(name) if name else None
    if isinstance(device, Mapping) and device.get("device"):
        return str(device["device"])
    return DEFAULT_SOUND_DEVICE


def uses_sound(bound: Any) -> bool:
    """Whether the setup names a sound device (``uses.sound``)."""
    return bool((getattr(bound.run, "uses", None) or {}).get("sound"))


def _fixed(result: str, detail: str = "") -> Callable[[], tuple[str, str]]:
    """A check whose result is known without running anything."""

    def run() -> tuple[str, str]:
        return result, detail

    return run


def plan_checks(plan: PrecheckPlan) -> list[Check]:
    """The checks of ``plan``, in table order."""
    bound = plan.bound
    checks: list[Check] = []
    checks += _serial_checks(plan)
    if plan.sound_device is not None:
        checks.append(_sound_check(plan.sound_device, plan.simulate))
    checks += _camera_checks(plan)
    checks += _service_checks(
        bound.services,
        plan.attach,
        plan.simulate,
        reach=plan.reach_services or not plan.simulate,
    )
    if plan.data_dir:
        checks.append(
            Check(
                "data dir",
                "write, free space",
                True,
                partial(_data_dir, plan.data_dir),
                DATA_DIR_TIMEOUT_S,
            )
        )
    # provenance, not a gate: run.json records the port whose liquid differs
    for line in getattr(bound, "substance_mismatches", ()) or ():
        checks.append(
            Check(
                line.partition(":")[0],
                "calibration substance",
                False,
                _fixed(WARN, line),
                1.0,
            )
        )
    for name, source in sorted((bound.secrets or {}).items()):
        checks.append(
            Check(
                f"secret {name}",
                "present",
                True,
                _fixed(OK, f"from {source}"),
                1.0,
            )
        )
    return checks


def _serial_checks(plan: PrecheckPlan) -> list[Check]:
    uses = plan.bound.run.uses
    seen: dict[str, str] = {}
    checks = []
    for role in SERIAL_ROLES:
        port = plan.bound.ports.get(role)
        if not port:
            continue
        device = f"{role} ({uses.get(role)})" if uses.get(role) else role
        opened = plan.opened is None or role in plan.opened
        if plan.simulate:
            checks.append(Check(device, "serial", opened, _fixed(SIMULATED), 1.0))
            continue
        if port in seen:
            checks.append(
                Check(
                    device,
                    "serial",
                    opened,
                    _fixed(OK, f"{port}: same port as {seen[port]}"),
                    1.0,
                )
            )
            continue
        seen[port] = role
        if opened:
            checks.append(
                Check(
                    device,
                    "serial open",
                    True,
                    partial(_serial_open, port),
                    SERIAL_TIMEOUT_S,
                )
            )
        else:
            checks.append(
                Check(
                    device,
                    "port present",
                    False,
                    partial(_serial_present, port),
                    1.0,
                )
            )
    return checks


def _sound_check(name: str, simulate: bool) -> Check:
    if simulate:
        return Check(f"sound ({name})", "output device", True, _fixed(SIMULATED), 1.0)
    return Check(
        f"sound ({name})",
        "output device",
        True,
        partial(_sound_device, name),
        SOUND_TIMEOUT_S,
    )


def _camera_checks(plan: PrecheckPlan) -> list[Check]:
    required = plan.camera_policy != "continue"
    checks = []
    for group in plan.camera_groups:
        label = f"cameras {group.name} ({group.backend})"
        if plan.simulate:
            checks.append(Check(label, "config", required, _fixed(SIMULATED), 1))
            continue
        checks.append(
            Check(
                label,
                "config",
                required,
                partial(_camera_config, group),
                CAMERA_CONFIG_TIMEOUT_S,
            )
        )
        settings = group.settings or {}
        token = settings.get("token")
        for agent, entry in sorted((settings.get("agents") or {}).items()):
            url = str((entry or {}).get("url") or "")
            checks.append(
                Check(
                    f"camera agent {agent}",
                    "agent status",
                    required,
                    partial(_agent_status, url, token),
                    HTTP_TIMEOUT_S + 1,
                )
            )
    return checks


def _service_checks(
    services: Mapping[str, Any],
    attach: bool | None,
    simulate: bool,
    *,
    reach: bool = True,
) -> list[Check]:
    checks = []
    for name, block in sorted(services.items()):
        if not isinstance(block, Mapping):
            continue
        url = str(block.get("url") or "")
        if name == OPEN_EPHYS:
            required = attach is None or attach
            if simulate:
                # a simulated run never attaches and never asks for the status
                what = "attach" if attach else "GET /api/status"
                checks.append(
                    Check(name, what, required, _fixed(SIMULATED, "not contacted"), 1)
                )
                continue
            if not url:
                checks.append(
                    Check(
                        name,
                        "GET /api/status",
                        required,
                        _fixed(FAIL, "no services.openephys.url on this host"),
                        1.0,
                    )
                )
                continue
            checks.append(
                Check(
                    name,
                    "GET /api/status",
                    required,
                    partial(_open_ephys, url),
                    HTTP_TIMEOUT_S + 1,
                )
            )
            continue
        if not url:
            continue
        if not reach:
            checks.append(
                Check(
                    name,
                    "tcp connect",
                    False,
                    _fixed(SIMULATED, "not contacted (--push reaches it)"),
                    1,
                )
            )
            continue
        checks.append(
            Check(
                name,
                "tcp connect",
                False,
                partial(_tcp_connect, url),
                TCP_TIMEOUT_S + 1,
            )
        )
    return checks


# ---------------------------------------------------------------------- checks


def _serial_open(port: str) -> tuple[str, str]:
    from murineshiftwork.logic.misc import serial_port_present

    if not serial_port_present(port):
        return FAIL, f"{port}: no such device"
    import serial

    try:
        # dsrdtr/rtscts off: toggling DTR resets Arduino-based devices (Bpod)
        device = serial.Serial(
            port=port, baudrate=115200, timeout=1, dsrdtr=False, rtscts=False
        )
        device.close()
    except (OSError, ValueError) as exc:  # serial.SerialException is an OSError
        return FAIL, f"{port}: {exc}"
    return OK, port


def _serial_present(port: str) -> tuple[str, str]:
    from murineshiftwork.logic.misc import serial_port_present

    if serial_port_present(port):
        return OK, f"{port} (not opened: the run does not use it)"
    return FAIL, f"{port}: no such device (the run does not use it)"


def _sound_device(name: str) -> tuple[str, str]:
    """The output device the run will open for ``name``, by the run's own lookup
    (:func:`~murineshiftwork.logic.sounds.resolve_output_device`): ok for the named
    device, a warning naming the device used for a fallback, a failure only when
    this host has no output device."""
    try:
        from murineshiftwork.logic.sounds import resolve_output_device

        found = resolve_output_device(name)
    except ImportError as exc:
        return FAIL, f"sound library not installed ({exc})"
    except Exception as exc:  # noqa: BLE001 - PortAudio errors have no common base
        return FAIL, f"device list not read: {type(exc).__name__}: {exc}"
    if found is None:
        return FAIL, f"no output device on this host (looked for {name!r})"
    where = f"[{found.index}] {found.name}"
    if found.how == "named":
        return OK, where
    what = "fallback device" if found.how == "fallback" else "default output"
    return WARN, f"{name!r} not found; the run uses the {what} {where}"


def _camera_config(group: Any) -> tuple[str, str]:
    from murineshiftwork.cli.preflight import _camera_group_errors

    errors = _camera_group_errors(group)
    if errors:
        return FAIL, "; ".join(errors)
    return OK, f"{group.backend} configured"


def agent_status_url(url: str) -> str:
    """A camera agent's status endpoint from its API URL (``http://host:port``,
    with or without ``/api/v1``, doubled slashes tolerated)."""
    from urllib.parse import urlsplit, urlunsplit

    address = url if "://" in url else f"http://{url}"
    parts = urlsplit(address)
    path = "/" + "/".join(p for p in parts.path.split("/") if p)
    path = path.rstrip("/")
    if not path.endswith(RCE_API_PREFIX):
        path += RCE_API_PREFIX
    return urlunsplit((parts.scheme, parts.netloc, f"{path}/agent/status", "", ""))


def _agent_status(url: str, token: Any) -> tuple[str, str]:
    import json
    import urllib.error
    import urllib.request

    if not url:
        return FAIL, "no address on this host"
    status_url = agent_status_url(url)
    secret = token.reveal() if hasattr(token, "reveal") else token
    secret = secret or os.environ.get("RCE_API_TOKEN", "")
    request = urllib.request.Request(status_url)
    if secret:
        request.add_header("Authorization", f"Bearer {secret}")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as resp:
            body = resp.read(65536).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return FAIL, f"{status_url}: token refused (HTTP {exc.code})"
        return FAIL, f"{status_url}: HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return FAIL, f"{status_url}: unreachable ({getattr(exc, 'reason', exc)})"
    try:
        state = (json.loads(body) or {}).get("status") or {}
    except (ValueError, AttributeError):
        state = {}
    dead = sorted(k for k, v in state.items() if v is False)
    if dead:
        return FAIL, f"{status_url}: agent threads not running: {dead}"
    return OK, f"{status_url} answers"


def oe_status_url(url: str) -> str:
    """Open Ephys' ``/api/status`` from its address (default port 37497)."""
    from urllib.parse import urlsplit

    parts = urlsplit(url if "://" in url else f"http://{url}")
    port = parts.port or OE_DEFAULT_PORT
    return f"{parts.scheme}://{parts.hostname}:{port}/api/status"


def _open_ephys(url: str) -> tuple[str, str]:
    import json
    import urllib.error
    import urllib.request

    try:
        status_url = oe_status_url(url)
    except ValueError as exc:
        return FAIL, f"bad URL {url!r}: {exc}"
    try:
        with urllib.request.urlopen(status_url, timeout=HTTP_TIMEOUT_S) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return FAIL, f"{status_url}: unreachable ({getattr(exc, 'reason', exc)})"
    try:
        mode = json.loads(body).get("mode", "")
    except (ValueError, AttributeError):
        mode = ""
    return OK, f"{status_url} answers" + (f", mode {mode}" if mode else "")


def _tcp_connect(url: str) -> tuple[str, str]:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url if "://" in url else f"http://{url}")
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        return FAIL, f"bad URL: {exc}"
    if not host:
        return FAIL, "no host in the URL"
    try:
        with socket.create_connection((host, port), timeout=TCP_TIMEOUT_S):
            pass
    except OSError as exc:
        return FAIL, f"{host}:{port} unreachable ({exc})"
    return OK, f"{host}:{port} reachable"


def _data_dir(path: str) -> tuple[str, str]:
    root = Path(path).expanduser()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return FAIL, f"{root}: cannot create: {exc}"
    probe = root / f".msw_precheck_{uuid.uuid4().hex[:8]}"
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        return FAIL, f"{root}: not writable: {exc}"
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()
    free_gb = shutil.disk_usage(root).free / 1e9
    detail = f"{root}: {free_gb:.1f} GB free"
    if free_gb < MIN_FREE_GB:
        return FAIL, f"{detail} (below {MIN_FREE_GB:g} GB)"
    if free_gb < WARN_FREE_GB:
        return WARN, f"{detail} (below {WARN_FREE_GB:g} GB)"
    return OK, detail


# ---------------------------------------------------------------------- run


def run_checks(checks: Sequence[Check], *, simulated: bool = False) -> PrecheckReport:
    """Run ``checks`` in parallel, each within its timeout; results in plan order.

    A failed optional check is reported as ``warn``; a check function's own
    ``warn`` stays a warning. Every check starts at once in its own daemon thread
    (a run has a handful): a check that never returns (a serial driver that
    blocks forever) fails at its timeout and its thread is abandoned, so it
    neither holds the other checks nor keeps msw from exiting.
    """
    runs = [_CheckRun(check) for check in checks]
    for run in runs:
        run.start()
    results = []
    for run in runs:
        result, detail, seconds = run.wait()
        if result == FAIL and not run.check.required:
            result = WARN
        results.append(
            CheckResult(
                run.check.device,
                run.check.check,
                result,
                run.check.required,
                seconds,
                detail,
            )
        )
    return PrecheckReport(results, simulated=simulated)


class _CheckRun:
    """One check in a daemon thread; its timeout counts from when it starts."""

    def __init__(self, check: Check) -> None:
        self.check = check
        self._done = threading.Event()
        self._begun = 0.0
        self._outcome: tuple[str, str, float] | None = None
        self.thread = threading.Thread(
            target=self._run, name=f"msw-precheck-{check.device}", daemon=True
        )

    def start(self) -> None:
        self._begun = time.monotonic()
        self.thread.start()

    def _run(self) -> None:
        try:
            result, detail = self.check.run()
        except Exception as exc:  # noqa: BLE001 - a check never stops the others
            logger.debug("precheck %s raised", self.check.device, exc_info=True)
            result, detail = FAIL, f"{type(exc).__name__}: {exc}"
        self._outcome = (result, detail, time.monotonic() - self._begun)
        self._done.set()

    def wait(self) -> tuple[str, str, float]:
        """The check's outcome, or a failure once it has run past its timeout."""
        left = self.check.timeout - (time.monotonic() - self._begun)
        if self._done.wait(max(left, 0.0)) and self._outcome is not None:
            return self._outcome
        timeout = self.check.timeout
        return FAIL, f"no answer within {timeout:g} s", timeout


def run_prechecks(plan: PrecheckPlan) -> PrecheckReport:
    """Plan and run the checks of ``plan``."""
    return run_checks(plan_checks(plan), simulated=plan.simulate)


# ---------------------------------------------------------------------- output

_STYLE: Final = {
    OK: "green",
    WARN: "yellow",
    FAIL: "bold red",
    SIMULATED: "cyan",
    SKIP: "dim",
}


def print_table(report: PrecheckReport, title: str = "Prechecks") -> None:
    """One table: device, check, result, time, detail."""
    from rich import get_console
    from rich.table import Table

    table = Table(title=title, title_justify="left")
    for column in ("device", "check", "result", "time", "detail"):
        table.add_column(column, overflow="fold", no_wrap=column == "result")
    for r in report.results:
        table.add_row(
            r.device,
            r.check + ("" if r.required else " (optional)"),
            f"[{_STYLE.get(r.result, '')}]{r.result}[/]",
            f"{r.seconds:.2f} s",
            r.detail,
        )
    get_console().print(table)


def log_results(report: PrecheckReport) -> None:
    """The results as log lines (the session log has no table)."""
    for r in report.results:
        level = logging.WARNING if r.result in (WARN, FAIL) else logging.DEBUG
        logger.log(
            level,
            "precheck %s %s: %s (%.2f s) %s",
            r.device,
            r.check,
            r.result,
            r.seconds,
            r.detail,
        )


def summary(report: PrecheckReport) -> str:
    counts = {s: sum(r.result == s for r in report.results) for s in _STYLE}
    parts = [f"{n} {s}" for s, n in counts.items() if n]
    return f"{len(report.results)} prechecks: " + ", ".join(parts)


def bind_failure_report(problems: Iterable[str]) -> PrecheckReport:
    """A report of one failed ``bind`` row per problem (a hardware check whose
    setup this host cannot bind)."""
    return PrecheckReport(
        [CheckResult("host", "bind", FAIL, True, 0.0, p) for p in problems],
        simulated=False,
    )
