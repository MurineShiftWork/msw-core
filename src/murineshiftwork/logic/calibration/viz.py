"""Valve calibration plots: one figure per box, from schema 3 calibrations.

A calibration is the JSON form of a schema 3 valve calibration (``points`` of
``{open_s, volume_ul}``, ``fit``, ``measured_at``, ``provenance``), as the config
holds it in ``state/machines.<machine>.yaml``. The curve drawn is the one a run
uses: the stored fit's coefficients, or a fit of the points when none is stored.

Figures are built with ``matplotlib.figure.Figure``, not pyplot: they are only
written to files, so no GUI backend (Tk) is ever started.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import matplotlib as mpl
import numpy as np
from matplotlib.figure import Figure

from murineshiftwork.logic.calibration.stored_fit import COEFFICIENTS


def _curve(calibration: Mapping[str, Any], x: np.ndarray) -> np.ndarray | None:
    """The calibration's volume curve at the open times ``x``; None when its
    points cannot be fitted."""
    from murineshiftwork.logic.calibration import valve_fitting

    fit = calibration.get("fit") or {}
    model = fit.get("model") or "exponential"
    coefficients = fit.get("coefficients")
    try:
        if coefficients:
            params = tuple(float(coefficients[k]) for k in COEFFICIENTS[model])
        else:
            points = [[p["open_s"], p["volume_ul"]] for p in calibration["points"]]
            params = valve_fitting.fit(points, model)
    except (KeyError, ValueError) as exc:
        logging.warning("calibration not fitted: %s", exc)
        return None
    return valve_fitting.predict_with(params, model, x)


def plot_box_calibrations(
    machine: str, box: str, valves: Mapping[int, Mapping[str, Any]]
) -> Figure:
    """One figure: each valve's points and curve, labelled with its date and source."""
    fig = Figure(figsize=(5, 4))
    ax = fig.subplots()
    colors = mpl.rcParams["axes.prop_cycle"].by_key()["color"]
    for i, (number, cal) in enumerate(sorted(valves.items())):
        color = colors[i % len(colors)]
        x = np.array([float(p["open_s"]) for p in cal["points"]])
        y = np.array([float(p["volume_ul"]) for p in cal["points"]])
        source = (cal.get("provenance") or {}).get("source") or "?"
        when = str(cal.get("measured_at") or "")[:10] or "?"
        ax.scatter(
            x, y, color=color, zorder=3, label=f"valve {number} ({when}, {source})"
        )
        xs = np.linspace(x.min() * 0.9, x.max() * 1.1, 200)
        ys = _curve(cal, xs)
        if ys is not None:
            ax.plot(xs, ys, color=color, linewidth=1.2, alpha=0.7)
    ax.set_title(f"{machine} / {box}", fontsize=10)
    ax.set_xlabel("Valve open time (s)")
    ax.set_ylabel("Volume (uL)")
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    return fig


def save_calibration_pdfs(
    boxes: Mapping[tuple[str, str], Mapping[int, Mapping[str, Any]]],
    output_dir: str | Path | None = None,
) -> list[str]:
    """One PDF per box, ``<machine>.<box>--<time>.pdf`` in ``output_dir`` (the
    working directory by default).

    ``boxes`` maps ``(machine, box)`` to the box's calibrated valves (number to
    calibration).

    Returns:
        The absolute paths of the PDFs written.
    """
    out_dir = Path(output_dir or ".").expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    saved: list[str] = []
    for (machine, box), valves in sorted(boxes.items()):
        if not valves:
            continue
        fig = plot_box_calibrations(machine, box, valves)
        path = out_dir / f"{machine}.{box}--{stamp}.pdf"
        fig.savefig(path, format="pdf", bbox_inches="tight")
        saved.append(str(path))
    return saved
