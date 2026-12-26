"""Stored valve fits: written once, checked against their points, used as stored."""

from __future__ import annotations

import pytest

pytest.importorskip("murineshiftwork.components.calibration")

from murineshiftwork.components.calibration import ValveCalibration  # noqa: E402

from murineshiftwork.logic.calibration import valve_fitting  # noqa: E402
from murineshiftwork.logic.calibration.stored_fit import (  # noqa: E402
    StoredFitError,
    fit_record,
    s_for_ul_function,
)

POINTS = [[0.01, 0.5], [0.03, 1.2], [0.05, 2.0], [0.08, 3.4], [0.1, 4.5]]


def _calibration(fit: dict, points=POINTS) -> dict:
    data = {
        "substance": "water",
        "measured_at": "2026-05-01T10:00:00+00:00",
        "points": [{"open_s": s, "volume_ul": ul} for s, ul in points],
        "fit": fit,
        "provenance": {"source": "procedure"},
    }
    return ValveCalibration.model_validate(data).model_dump(mode="json")


@pytest.mark.parametrize("model", ["exponential", "linear"])
def test_a_stored_fit_gives_the_open_times_of_a_fresh_fit(model):
    cal = _calibration(fit_record(POINTS, model))
    s_for_ul, stored = s_for_ul_function(cal)
    assert stored
    for volume in (1.0, 2.0, 5.0):
        assert s_for_ul(volume) == valve_fitting.s_for_ul(POINTS, model, volume)


def test_without_a_stored_fit_the_points_are_fitted():
    s_for_ul, stored = s_for_ul_function(_calibration({"model": "linear"}))
    assert not stored
    assert s_for_ul(2.0) == valve_fitting.s_for_ul(POINTS, "linear", 2.0)


def test_edited_coefficients_are_refused():
    fit = fit_record(POINTS, "exponential")
    fit["coefficients"]["a"] *= 1.1
    with pytest.raises(StoredFitError, match="refit the calibration"):
        s_for_ul_function(_calibration(fit))


def test_new_points_with_an_old_fit_are_refused_at_load():
    fit = fit_record(POINTS, "exponential")
    with pytest.raises(ValueError, match="points changed after the fit"):
        _calibration(fit, points=[*POINTS[:-1], [0.1, 4.7]])


def test_points_that_do_not_fit_raise():
    with pytest.raises(ValueError, match="Too few"):
        fit_record(POINTS[:2], "exponential")
