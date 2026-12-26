"""Valve fits stored with their calibration, and checked before use.

A schema 3 valve calibration may store its fit: the coefficients, their r² on the
points and the hash of the points they were fitted to (``fit.points_sha256``).
msw-io refuses a calibration whose points no longer match that hash. Before using
the coefficients, :func:`stored_s_for_ul` also recomputes r² from them on the
points: a hand-edited coefficient changes it, and the calibration is refused
instead of delivering volumes from a curve nobody fitted.

A calibration without a stored fit is fitted when it is used, as in v2.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import cache
from typing import Any, Final

R2_TOLERANCE: Final = 1e-6
"""Largest difference between the stored r² and the one the coefficients give."""

COEFFICIENTS: Final = {"exponential": ("a", "b", "c"), "linear": ("a", "b")}


class StoredFitError(ValueError):
    """A stored fit does not reproduce its r² on the calibration's points."""


def fit_record(points: list[list[float]], model: str) -> dict[str, Any]:
    """The ``fit`` block to store for ``[[open_s, volume_ul], ...]`` points.

    Raises:
        ValueError: the points cannot be fitted.
    """
    from murineshiftwork.components.calibration import (
        CalibrationPoint,
        points_sha256,
    )

    from murineshiftwork.logic.calibration import valve_fitting

    params = valve_fitting.fit(points, model)
    return {
        "model": model,
        "coefficients": dict(zip(COEFFICIENTS[model], params, strict=True)),
        "r2": valve_fitting.r_squared(points, model, params),
        "points_sha256": points_sha256(
            [CalibrationPoint(open_s=p[0], volume_ul=p[1]) for p in points]
        ),
    }


def s_for_ul_function(calibration: Mapping[str, Any]) -> tuple[Callable, bool]:
    """``(volume_ul -> open_s, stored)`` for a calibration as JSON data.

    With a stored fit the coefficients are checked and used; without one the points
    are fitted. Results are memoised per volume.

    Raises:
        StoredFitError: the stored coefficients do not reproduce the stored r².
        ValueError: the points cannot be fitted.
    """
    fit = calibration.get("fit") or {}
    model = fit.get("model") or "exponential"
    points = tuple(
        (float(p["open_s"]), float(p["volume_ul"])) for p in calibration["points"]
    )
    coefficients = fit.get("coefficients")
    if coefficients:
        params = tuple(float(coefficients[k]) for k in COEFFICIENTS[model])
        return _checked(points, model, params, fit.get("r2")), True
    return _fitted(points, model), False


@cache
def _checked(
    points: tuple[tuple[float, float], ...],
    model: str,
    params: tuple[float, ...],
    stored_r2: float | None,
) -> Callable[[float], float]:
    from murineshiftwork.logic.calibration import valve_fitting

    pairs = [list(p) for p in points]
    r2 = valve_fitting.r_squared(pairs, model, params)
    if stored_r2 is None or abs(r2 - stored_r2) > R2_TOLERANCE:
        raise StoredFitError(
            f"the stored {model} coefficients give r2 {r2:.6f} on the points, not "
            f"the stored {stored_r2}; the fit was edited or belongs to other points"
            ": refit the calibration"
        )

    @cache
    def s_for_ul(volume_ul: float) -> float:
        return valve_fitting.s_for_ul_with(pairs, model, params, volume_ul)

    return s_for_ul


@cache
def _fitted(
    points: tuple[tuple[float, float], ...], model: str
) -> Callable[[float], float]:
    from murineshiftwork.logic.calibration import valve_fitting

    pairs = [list(p) for p in points]
    params = valve_fitting.fit(pairs, model)

    @cache
    def s_for_ul(volume_ul: float) -> float:
        return valve_fitting.s_for_ul_with(pairs, model, params, volume_ul)

    return s_for_ul
