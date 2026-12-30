"""``msw action``: one valve action on a setup's Bpod, from the schema 3 config.

The config is read as ``msw run`` reads it (the tree of ``-cd`` or the host file's
``paths.config``, and the ``-f`` files). The setup's check run (machine and setup
levels, no task) is bound on this host, which gives:

- the Bpod: the device the setup uses as ``bpod`` (named by its role or its device
  name), and its port from the machine's ``port`` or ``port_by_path``;
- the valves: the numbers the setup's box declares (``valves: {n: {}}``); any other
  valve is refused, so a valve the box does not have never opens;
- the open time: ``duration_s``, or ``volume_ul`` turned into an open time through
  the valve's calibration in force (``state/machines.<machine>.yaml``), the one a
  run uses.

Before anything opens, the setup's session lock is taken: a live session on the
setup refuses the action. ``--simulate`` binds without the device links, prints
what would happen and opens nothing.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

#: action name to its defaults (open time, pulses, pause between pulses)
ACTIONS: Final[dict[str, dict[str, float]]] = {
    "valve_pulse": {"duration_s": 0.025, "n_pulses": 1, "inter_pulse_s": 0.150},
    "valve_flush": {"duration_s": 0.050, "n_pulses": 200, "inter_pulse_s": 0.100},
}
PARAMS: Final = ("valve_id", "duration_s", "volume_ul", "n_pulses", "inter_pulse_s")
EXIT_REFUSED: Final = 1


class ActionError(Exception):
    """The action is refused before any device opens."""


@dataclass(frozen=True)
class ValvePlan:
    """One valve action, resolved and checked."""

    setup: str
    action: str
    device: str
    port: str
    box: str
    valve: int
    duration_s: float
    n_pulses: int
    inter_pulse_s: float
    volume_ul: float | None
    calibration: str

    def params(self) -> dict[str, Any]:
        """The parameters the Bpod action driver takes."""
        return {
            "valve_id": self.valve,
            "duration_s": self.duration_s,
            "n_pulses": self.n_pulses,
            "inter_pulse_s": self.inter_pulse_s,
        }

    def describe(self) -> str:
        volume = (
            f" ({self.volume_ul:g} ul per pulse)" if self.volume_ul is not None else ""
        )
        return (
            f"{self.action}: valve {self.valve} of box {self.box!r} on "
            f"{self.device} ({self.port or 'no port'}): {self.n_pulses} pulse(s) of "
            f"{self.duration_s:.4f} s{volume}, {self.inter_pulse_s:.3f} s apart; "
            f"{self.calibration}"
        )


def parse_params(items: Sequence[str]) -> dict[str, Any]:
    """``KEY=VALUE`` items as numbers.

    Raises:
        ActionError: an item without ``=``, an unknown key, or a value that is not
            a number.
    """
    out: dict[str, Any] = {}
    for item in items:
        key, sep, value = str(item).partition("=")
        key = key.strip()
        if not sep or not key:
            raise ActionError(f"{item!r}: give parameters as KEY=VALUE")
        if key not in PARAMS:
            raise ActionError(f"unknown parameter {key!r}; known: {', '.join(PARAMS)}")
        try:
            number = float(value)
        except ValueError:
            raise ActionError(f"{key}={value!r}: a number expected") from None
        if key in ("valve_id", "n_pulses"):
            if not number.is_integer() or number < 1:
                raise ActionError(f"{key}={value!r}: a whole number >= 1 expected")
            out[key] = int(number)
        else:
            if number <= 0:
                raise ActionError(f"{key}={value!r}: a number > 0 expected")
            out[key] = number
    return out


def plan_action(
    bound: Any, setup: str, device: str, action: str, params: Mapping[str, Any]
) -> ValvePlan:
    """Check one action against the bound setup and resolve its open time.

    Raises:
        ActionError: an unknown action, a device the setup does not use as its Bpod,
            no box, a valve the box does not declare, both or neither of the
            calibration's inputs where one is needed, or a valve without a
            calibration when a volume is asked for.
    """
    if action not in ACTIONS:
        raise ActionError(f"unknown action {action!r}; known: {', '.join(ACTIONS)}")
    uses = {str(k): str(v) for k, v in dict(bound.run.uses).items()}
    role = (
        device
        if device in uses
        else next((r for r, name in uses.items() if name == device), "")
    )
    if not role:
        used = ", ".join(f"{r} ({n})" for r, n in sorted(uses.items()))
        raise ActionError(
            f"setup {setup!r} uses no device {device!r}; it uses: {used or 'none'}"
        )
    name = uses[role]
    kind = (bound.devices.get(name) or {}).get("type")
    if kind != "bpod":
        raise ActionError(
            f"device {name!r} ({role}) is a {kind}; valve actions run on a bpod"
        )
    box = uses.get("box", "")
    if not box:
        raise ActionError(f"setup {setup!r} uses no box: it has no valves")
    declared = sorted(int(n) for n in (bound.boxes.get(box) or {}).get("valves") or {})
    if "valve_id" not in params:
        raise ActionError(
            f"give the valve: valve_id=N (box {box!r} has valves {_numbers(declared)})"
        )
    valve = int(params["valve_id"])
    if valve not in declared:
        raise ActionError(
            f"{action} valve [{valve}] is not on box {box} of "
            f"{bound.run.machine.name} (valve_id); the box declares {declared}"
        )
    if "duration_s" in params and "volume_ul" in params:
        raise ActionError("give duration_s or volume_ul, not both")
    defaults = ACTIONS[action]
    fit = bound.valves.get(valve)
    volume = params.get("volume_ul")
    if volume is not None:
        if fit is None:
            raise ActionError(
                f"valve {valve} of box {box!r} has no calibration: give duration_s "
                "instead of volume_ul, or calibrate the valve"
            )
        duration = float(bound.valve_s_for_ul(valve, float(volume)))
    else:
        duration = float(params.get("duration_s", defaults["duration_s"]))
    return ValvePlan(
        setup=setup,
        action=action,
        device=name,
        port=str(bound.ports.get(role) or ""),
        box=box,
        valve=valve,
        duration_s=duration,
        n_pulses=int(params.get("n_pulses", defaults["n_pulses"])),
        inter_pulse_s=float(params.get("inter_pulse_s", defaults["inter_pulse_s"])),
        volume_ul=float(volume) if volume is not None else None,
        calibration=_calibration_note(fit),
    )


def _calibration_note(fit: Any) -> str:
    if fit is None:
        return "valve not calibrated"
    age = f", {fit.age_days} days old" if fit.age_days is not None else ""
    stale = ", stale: recalibrate" if fit.stale else ""
    return f"calibration of {fit.measured_at[:10] or 'unknown date'}{age}{stale}"


def _numbers(numbers: Sequence[int]) -> str:
    return ", ".join(map(str, numbers)) or "none"


def resolve_action(
    setup: str,
    device: str,
    action: str,
    params: Sequence[str],
    config: Mapping[str, Any],
    *,
    simulate: bool = False,
) -> ValvePlan:
    """Read the schema 3 config as a run does, bind the setup and plan the action.

    ``config`` holds ``config_dir``, ``files`` and ``host_set`` as the command
    line gives them. Without ``simulate`` the Bpod's device link must exist.

    Raises:
        ActionError, ConfigSourceError, RunV3Error, ConfigError, BindError.
    """
    from murineshiftwork.logic.config_source import config_source
    from murineshiftwork.logic.run_v3 import V3Config

    values = parse_params(params)
    source = config_source(
        config.get("config_dir") or "", config.get("files") or [], need_aliases=False
    )
    # bound without device links: the action needs the Bpod's link only, not those
    # of the setup's other devices (a scale or stage that is unplugged)
    bound = V3Config.from_source(source).bind_setup(
        setup, host_set=config.get("host_set") or [], secrets_for=()
    )
    plan = plan_action(bound, setup, device, action, values)
    if not simulate and not Path(plan.port).exists():
        raise ActionError(
            f"devices.{plan.device}: {plan.port} does not exist; is the bpod "
            "plugged in?"
        )
    return plan


def execute(plan: ValvePlan) -> None:
    """Open the Bpod at the plan's port and run the action, holding the setup's lock."""
    from murineshiftwork.hardware.bpod.actions import BpodActionDriver
    from murineshiftwork.hardware.bpod.factory import BpodFactory
    from murineshiftwork.logic.config.models import ActionRequest

    request = ActionRequest(
        setup=plan.setup, device=plan.device, action=plan.action, params=plan.params()
    )
    with BpodFactory(serial_port=plan.port) as bpod:
        bpod.open()
        BpodActionDriver(bpod).dispatch(request)


def run_action(
    setup: str = "",
    device: str = "",
    action: str = "",
    params: Sequence[str] | None = None,
    config_dir: str = "",
    files: Sequence[str] | None = None,
    host_set: Sequence[str] | None = None,
    simulate: bool = False,
    **_: Any,
) -> None:
    """Handler for ``msw action``: one line on refusal (exit 1), else the plan."""
    from murineshiftwork.config import ConfigError

    from murineshiftwork.logic.bind import BindError
    from murineshiftwork.logic.config_source import ConfigSourceError
    from murineshiftwork.logic.run_v3 import RunV3Error
    from murineshiftwork.logic.session_lock import SessionLockError, SetupLock

    config = {
        "config_dir": config_dir,
        "files": list(files or []),
        "host_set": list(host_set or []),
    }
    try:
        plan = resolve_action(
            setup, device, action, params or [], config, simulate=simulate
        )
        with SetupLock(setup, leave_stale=True):
            if simulate:
                print(f"simulate: {plan.describe()}")
                print("simulate: nothing opened")
                return
            print(plan.describe())
            execute(plan)
    except BindError as exc:
        _refuse("; ".join(exc.problems))
    except (
        ActionError,
        ConfigSourceError,
        RunV3Error,
        ConfigError,
        SessionLockError,
    ) as exc:
        _refuse(str(exc))
    print("done")


def _refuse(message: str) -> None:
    lines = [line.strip() for line in str(message).strip().splitlines() if line.strip()]
    print(f"msw action refused: {'; '.join(lines)}", file=sys.stderr)
    sys.exit(EXIT_REFUSED)
