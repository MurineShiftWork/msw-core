"""Errors ``msw`` reports as a one-line refusal rather than a traceback."""

from __future__ import annotations

import pytest
from msw_plugin_api.camera import UNIT_MISSING, UnitResult

from murineshiftwork.cli import _is_refusal
from murineshiftwork.hardware.camera.session import CameraStartError

MISSING = [("rce", UnitResult(name="bottom", ok=False, state=UNIT_MISSING))]


@pytest.mark.parametrize("config_v3", [None, "tree"], ids=["v2", "v3"])
def test_a_camera_failing_preflight_is_a_refusal(config_v3):
    args = {"command": "run", "config_v3": config_v3}
    assert _is_refusal(args, CameraStartError("preflight", MISSING))


def test_a_camera_failing_at_start_is_not():
    args = {"command": "run", "config_v3": None}
    assert not _is_refusal(args, CameraStartError("start", MISSING))
