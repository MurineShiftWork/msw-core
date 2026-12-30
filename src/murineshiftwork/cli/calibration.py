"""``msw calibration``: the valve calibrations of the schema 3 config.

The config is read as ``msw run`` reads it (the tree of ``-cd`` or the host file's
``paths.config``, and the ``-f`` files). Calibrations are state: the tree holds them
in ``state/machines.<machine>.yaml`` (``machines.<m>.boxes.<b>.valves.<n>.
calibration``), and the box in ``machines/<m>.yaml`` only declares its valves. The
loaded config merges the two, so a calibration is found under its machine's box
whichever file holds it.

Nothing here writes a calibration. A calibration procedure (``msw run -t
_calibration_liquid_static``) records its result as a state update of the run, which
goes where the run's ``state_write`` says (``--state-to``, the host policy); a
simulated run records it and never applies it.

``plot`` reads the calibrations only, so it needs no host file of that machine: one
PDF per box with calibrated valves.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from typing import Any


class CalibrationError(Exception):
    """The setup or machine asked for is not in the config."""


def box_calibrations(
    document: Any, *, setup: str = "", machine: str = ""
) -> dict[tuple[str, str], dict[int, dict[str, Any]]]:
    """The calibrated valves of every box, as JSON data, by ``(machine, box)``:
    of ``setup``'s box only, of ``machine``'s boxes, or of every box.

    Raises:
        CalibrationError: an unknown setup or machine, or a setup without a box.
    """
    machines = document.machines
    boxes: list[tuple[str, str]]
    if setup:
        entry = document.setups.get(setup)
        if entry is None:
            raise CalibrationError(f"no setup {setup!r} in the config")
        box = (entry.uses or {}).get("box")
        if not box:
            raise CalibrationError(f"setup {setup!r} uses no box")
        boxes = [(entry.machine, box)]
    elif machine:
        if machine not in machines:
            raise CalibrationError(f"no machine {machine!r} in the config")
        boxes = [(machine, b) for b in machines[machine].boxes]
    else:
        boxes = [(m, b) for m, entry in machines.items() for b in entry.boxes]
    out: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}
    for m, b in boxes:
        valves = machines[m].boxes[b].valves
        out[(m, b)] = {
            int(n): v.calibration.model_dump(mode="json", exclude_none=True)
            for n, v in valves.items()
            if v.calibration is not None
        }
    return out


def run_calibration(
    action: str = "plot",
    setup: str = "",
    machine: str = "",
    output_dir: str = ".",
    config_dir: str = "",
    files: Sequence[str] | None = None,
    **_: Any,
) -> None:
    """Handler for ``msw calibration plot``."""
    from murineshiftwork.config import ConfigError

    from murineshiftwork.logic.calibration import save_calibration_pdfs
    from murineshiftwork.logic.config_source import ConfigSourceError, config_source
    from murineshiftwork.logic.run_v3 import RunV3Error, V3Config

    if setup and machine:
        _refuse("give --setup or --machine, not both")
    try:
        source = config_source(config_dir, list(files or []), need_aliases=False)
        document = V3Config.from_source(source).bridge.document
        boxes = box_calibrations(document, setup=setup, machine=machine)
    except (CalibrationError, ConfigSourceError, RunV3Error, ConfigError) as exc:
        _refuse(str(exc))
    saved = save_calibration_pdfs(boxes, output_dir)
    for path in saved:
        print(f"Saved: {path}")
    if not saved:
        print(f"no valve calibrations in {_where(boxes)}")


def _where(boxes: Mapping[tuple[str, str], Any]) -> str:
    if not boxes:
        return "the config (no boxes)"
    return ", ".join(f"{m}/{b}" for m, b in sorted(boxes))


def _refuse(message: str) -> None:
    lines = [line.strip() for line in str(message).strip().splitlines() if line.strip()]
    print(f"msw calibration refused: {'; '.join(lines)}", file=sys.stderr)
    sys.exit(1)
