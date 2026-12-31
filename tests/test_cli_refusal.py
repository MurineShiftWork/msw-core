"""Errors ``msw`` reports in one line rather than with a traceback."""

from __future__ import annotations

import logging

import pytest
from msw_plugin_api.camera import UNIT_MISSING, UnitResult

from murineshiftwork import cli
from murineshiftwork.cli import _expected_failure
from murineshiftwork.hardware.camera.session import CameraStartError
from murineshiftwork.logic.errors import RunRefusedError
from murineshiftwork.logic.session_lock import SessionLockError

MISSING = [("rce", UnitResult(name="bottom", ok=False, state=UNIT_MISSING))]


@pytest.mark.parametrize("config_v3", [None, "tree"], ids=["v2", "v3"])
def test_a_camera_failing_preflight_is_a_refusal(config_v3):
    args = {"command": "run", "config_v3": config_v3}
    assert _expected_failure(args, CameraStartError("preflight", MISSING)) == "refused"


@pytest.mark.parametrize("config_v3", [None, "tree"], ids=["v2", "v3"])
def test_a_camera_failing_at_start_aborts_the_run(config_v3):
    args = {"command": "run", "config_v3": config_v3}
    assert _expected_failure(args, CameraStartError("start", MISSING)) == "aborted"


@pytest.mark.parametrize(
    "exc",
    [
        RunRefusedError("No valve calibration for rewarded port(s) [2]"),
        SessionLockError("setup 'rig-a' is in use by a running session"),
    ],
)
def test_a_task_refusal_and_a_setup_in_use_are_refusals(exc):
    assert _expected_failure({"command": "run", "config_v3": None}, exc) == "refused"


def test_an_unexpected_error_is_not():
    assert _expected_failure({"command": "run"}, ValueError("bug")) is None


def _run_cli_raising(monkeypatch, exc):
    def _boom(**kwargs):
        raise exc

    monkeypatch.setattr(cli, "patch_logging_levels", lambda: None)
    monkeypatch.setattr(cli, "patch_user_settings", lambda: None)
    monkeypatch.setattr(cli, "parse_args", lambda args: {"command": "x", "func": _boom})
    with pytest.raises(SystemExit) as excinfo:
        cli.run_cli("cmd", "arg")
    return excinfo.value.code


@pytest.mark.parametrize(
    ("exc", "line"),
    [
        (
            RunRefusedError("no valve calibration"),
            "msw x refused: no valve calibration",
        ),
        (
            CameraStartError("start", MISSING),
            "msw x aborted: camera start failed for 1 camera(s):\n  rce/bottom: missing",
        ),
    ],
)
def test_an_expected_failure_prints_one_line_and_exits_1(
    monkeypatch, caplog, exc, line
):
    caplog.set_level(logging.DEBUG)
    assert _run_cli_raising(monkeypatch, exc) == 1
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error.getMessage() == line
    assert error.exc_info is None  # no traceback on the console
    (debug,) = [r for r in caplog.records if r.exc_info]
    assert debug.levelno == logging.DEBUG  # the central log file keeps it


def test_the_refusal_line_drops_the_message_padding(monkeypatch, caplog):
    assert (
        _run_cli_raising(monkeypatch, RunRefusedError("\n\n\tUnknown subject 'x'\n"))
        == 1
    )
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error.getMessage() == "msw x refused: Unknown subject 'x'"


def test_a_missing_optional_package_aborts_in_one_line(monkeypatch, caplog):
    exc = ModuleNotFoundError("No module named 'plotlib'", name="plotlib.qt")
    assert _expected_failure({"command": "run"}, exc) == "aborted"
    assert _run_cli_raising(monkeypatch, exc) == 1
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error.getMessage().startswith(
        "msw x aborted: the package 'plotlib' is not installed in this environment"
    )


def test_a_broken_msw_install_keeps_its_traceback():
    exc = ModuleNotFoundError("No module named 'x'", name="murineshiftwork.x")
    assert _expected_failure({"command": "run"}, exc) is None


def test_a_setup_without_a_file_refuses_a_hardware_run(tmp_path):
    from murineshiftwork.cli.evaluate import _refuse_missing_setup
    from murineshiftwork.logic.errors import SetupFileMissingError

    (tmp_path / "setups").mkdir()
    (tmp_path / "setups" / "rig-a.yaml").write_text("{}", encoding="utf-8")
    args = {"config_dir": str(tmp_path), "setup": "rig-b"}
    with pytest.raises(SetupFileMissingError, match="setups: rig-a") as err:
        _refuse_missing_setup(args)
    assert _expected_failure({"command": "run"}, err.value) == "refused"
    _refuse_missing_setup({**args, "simulate": True})  # falls back, as before
    _refuse_missing_setup({**args, "setup": "rig-a"})


def test_a_host_that_cannot_attach_refuses_in_one_line():
    from murineshiftwork.cli.evaluate import _host_unavailable

    with pytest.raises(RuntimeError) as err:
        _host_unavailable({}, "openephys", "", "no URL: set services.openephys.url")
    assert _expected_failure({"command": "run"}, err.value) == "refused"
    assert "\n" not in str(err.value)
    assert str(err.value).startswith("--host openephys could not attach: no URL")
