"""Barcode settings are recorded in session.yaml when a barcode is first sent."""

from __future__ import annotations

import yaml

from murineshiftwork.logic.barcode import (
    BarcodeConfig,
    BarcodeTTL,
    barcode_record,
    set_barcode_sink,
)
from murineshiftwork.logic.task_process import update_session_yaml


def test_each_distinct_setting_is_reported_once():
    seen: list[list[dict]] = []
    set_barcode_sink(seen.append)
    try:
        slow = BarcodeTTL(BarcodeConfig(bit_duration_ms=100, init_duration_ms=100))
        default = BarcodeTTL(BarcodeConfig())
        for ttl in (slow, slow, default, slow):
            ttl.prepare()
    finally:
        set_barcode_sink(None)
    assert len(seen) == 2
    assert [r["bit_duration_ms"] for r in seen[-1]] == [100.0, 35.0]
    assert seen[-1][0]["total_duration_ms"] == 6 * 100 + 37 * 100


def test_no_sink_records_nothing():
    set_barcode_sink(None)
    BarcodeTTL().prepare()  # no error, nothing to write to


def test_failing_sink_does_not_stop_the_barcode():
    def broken(_):
        raise OSError("disk full")

    set_barcode_sink(broken)
    try:
        value, _, timing = BarcodeTTL().prepare()
    finally:
        set_barcode_sink(None)
    assert timing and isinstance(value, int)


def test_written_to_session_yaml(tmp_path):
    base = tmp_path / "s1__20260101_000000"
    set_barcode_sink(lambda sent: update_session_yaml(str(base), barcodes=sent))
    try:
        BarcodeTTL(BarcodeConfig(bit_duration_ms=100, init_duration_ms=100)).prepare()
    finally:
        set_barcode_sink(None)
    (path,) = tmp_path.glob("*session.yaml")
    data = yaml.safe_load(path.read_text())
    assert data["barcodes"] == [
        barcode_record(BarcodeConfig(bit_duration_ms=100, init_duration_ms=100))
    ]
    assert data["barcodes"][0]["bit_order"] == "lsb_first"


def test_recorded_before_the_wall_time_is_taken(monkeypatch):
    from ttl_barcoder.core.barcode_ttl import BarcodeTTL as Base

    order: list[str] = []
    real = Base.prepare

    def base_prepare(self):
        order.append("wall time")
        return real(self)

    monkeypatch.setattr(Base, "prepare", base_prepare)
    set_barcode_sink(lambda _: order.append("recorded"))
    try:
        BarcodeTTL().prepare()
    finally:
        set_barcode_sink(None)
    assert order == ["recorded", "wall time"]


class _Sma:
    """Records add_state calls like a pybpodapi StateMachine."""

    def __init__(self):
        self.states: list[dict] = []

    def add_state(self, **kwargs):
        self.states.append(kwargs)


def test_end_barcode_starts_with_a_quiet_line():
    from murineshiftwork.logic.barcode import (
        BARCODE_FIRST_STATE_NAME,
        END_BARCODE_QUIET_STATE_NAME,
        end_barcode_quiet_s,
        inject_end_barcode_states,
    )

    seen: list[list[dict]] = []
    set_barcode_sink(seen.append)
    try:
        ttl = BarcodeTTL(BarcodeConfig(bit_duration_ms=100, init_duration_ms=100))
        _, _, timing = ttl.prepare()
        sma = inject_end_barcode_states(_Sma(), ttl, timing, "BNC1")
    finally:
        set_barcode_sink(None)

    quiet, first = sma.states[0], sma.states[1]
    assert quiet["state_name"] == END_BARCODE_QUIET_STATE_NAME
    assert quiet["output_actions"] == [("BNC1", 0)]
    assert quiet["state_change_conditions"] == {"Tup": BARCODE_FIRST_STATE_NAME}
    assert first["state_name"] == BARCODE_FIRST_STATE_NAME
    assert quiet["state_timer"] == end_barcode_quiet_s(timing) >= 1.0
    # the start barcode settings, then the end barcode with its gap
    assert "quiet_before_ms" not in seen[-1][0]
    assert seen[-1][1]["quiet_before_ms"] == quiet["state_timer"] * 1000


def test_end_barcode_gap_exceeds_the_longest_low_run():
    from murineshiftwork.logic.barcode import end_barcode_quiet_s

    timing = [(True, 100.0), (False, 100.0), (False, 700.0), (True, 100.0)]
    assert end_barcode_quiet_s(timing) == 1.6
    assert end_barcode_quiet_s([(True, 10.0)], min_quiet_s=1.5) == 1.5
