"""A missing hardware driver names the extra that installs it."""

import builtins

import pytest


@pytest.fixture
def no_drivers(monkeypatch):
    real = builtins.__import__

    def fake(name, *args, **kwargs):
        if name.split(".")[0] in {"one_axis_stage", "pypulsepal"}:
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake)


def test_stage_names_its_extra(no_drivers):
    from murineshiftwork.hardware.stage import StageDevice

    dev = StageDevice.__new__(StageDevice)
    dev._simulate = False
    with pytest.raises(ImportError, match=r"murineshiftwork\[stage\]"):
        dev._open()


def test_pulsepal_names_its_extra(no_drivers):
    from murineshiftwork.hardware.pulsepal.device import PulsePalDevice

    dev = PulsePalDevice.__new__(PulsePalDevice)
    dev._simulate = False
    with pytest.raises(ImportError, match=r"murineshiftwork\[pulsepal\]"):
        dev._open()
