"""Prechecks: the plan from a bound run, the parallel runner with its timeouts, and each
check against local stand-ins (a closed localhost port, a tiny HTTP server, a pty)."""

from __future__ import annotations

import dataclasses
import http.server
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from murineshiftwork.logic import prechecks as pc
from murineshiftwork.logic.config.models import CameraGroup

# ---------------------------------------------------------------- stand-ins


def _closed_port() -> int:
    """A localhost port nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict]] = {}
    seen: list[dict[str, str]] = []

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.seen.append({"path": self.path, **dict(self.headers)})
        code, body = self.routes.get(self.path, (404, {}))
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[tuple[str, type[_Handler]]]:
    handler = type("H", (_Handler,), {"routes": {}, "seen": []})
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"127.0.0.1:{httpd.server_address[1]}", handler
    httpd.shutdown()
    httpd.server_close()


def _bound(
    ports: dict[str, str] | None = None,
    services: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
) -> Any:
    ports = ports or {}
    return SimpleNamespace(
        run=SimpleNamespace(uses={role: f"{role}-1" for role in ports}),
        ports=ports,
        services=services or {},
        secrets=secrets or {},
    )


def _by_device(report: pc.PrecheckReport) -> dict[str, pc.CheckResult]:
    return {r.device: r for r in report.results}


# ---------------------------------------------------------------- runner


def _sleep(seconds: float, result: str = pc.OK):
    def run() -> tuple[str, str]:
        time.sleep(seconds)
        return result, f"slept {seconds}"

    return run


def test_checks_run_in_parallel_and_keep_their_order() -> None:
    checks = [pc.Check(f"d{i}", "sleep", True, _sleep(0.4), 5) for i in range(4)]
    start = time.monotonic()
    report = pc.run_checks(checks)
    assert time.monotonic() - start < 1.2  # 4 x 0.4 s serially
    assert [r.device for r in report.results] == ["d0", "d1", "d2", "d3"]
    assert report.ok and all(r.seconds >= 0.35 for r in report.results)


def test_a_check_past_its_timeout_fails_without_holding_the_others() -> None:
    checks = [
        pc.Check("slow", "sleep", True, _sleep(3), 0.3),
        pc.Check("fast", "sleep", True, _sleep(0), 5),
    ]
    start = time.monotonic()
    report = pc.run_checks(checks)
    assert time.monotonic() - start < 2
    slow, fast = report.results
    assert (slow.result, slow.detail) == (pc.FAIL, "no answer within 0.3 s")
    assert fast.result == pc.OK


def test_a_failed_optional_check_warns_and_a_raising_one_fails() -> None:
    def boom() -> tuple[str, str]:
        raise OSError("gone")

    report = pc.run_checks(
        [
            pc.Check("svc", "tcp", False, lambda: (pc.FAIL, "down"), 1),
            pc.Check("dev", "open", True, boom, 1),
        ]
    )
    svc, dev = report.results
    assert (svc.result, dev.result) == (pc.WARN, pc.FAIL)
    assert dev.detail == "OSError: gone"
    assert report.warned == [svc] and report.failed == [dev]
    assert report.refusal() == "prechecks failed: dev (open): OSError: gone"
    record = report.record()
    assert record["ok"] is False and record["simulated"] is False
    assert record["checks"][0] == {
        "device": "svc",
        "check": "tcp",
        "result": "warn",
        "required": False,
        "seconds": record["checks"][0]["seconds"],
        "detail": "down",
    }


# ---------------------------------------------------------------- plan


def test_a_simulated_run_opens_no_port_sound_device_or_camera(monkeypatch) -> None:
    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("opened in a simulated run")

    monkeypatch.setattr("serial.Serial", refuse)
    monkeypatch.setattr(pc, "_sound_device", refuse)
    monkeypatch.setattr(pc, "_camera_config", refuse)
    monkeypatch.setattr(pc, "_agent_status", refuse)
    group = CameraGroup(
        name="top", backend="rce", settings={"agents": {"a": {"url": "x"}}}
    )
    plan = pc.PrecheckPlan(
        bound=_bound({"bpod": "/dev/ttyX0", "scale": "/dev/ttyX1"}),
        opened=frozenset({"bpod"}),
        camera_groups=[group],
        sound_device="card",
        simulate=True,
    )
    report = pc.run_prechecks(plan)
    assert report.simulated and report.ok
    rows = [(r.device, r.result, r.required) for r in report.results]
    assert rows == [
        ("bpod (bpod-1)", pc.SIMULATED, True),
        ("scale (scale-1)", pc.SIMULATED, False),
        ("sound (card)", pc.SIMULATED, True),
        ("cameras top (rce)", pc.SIMULATED, True),
    ]


def test_each_port_is_opened_once(monkeypatch) -> None:
    opened: list[str] = []

    def serial_open(port: str) -> tuple[str, str]:
        opened.append(port)
        return pc.OK, port

    monkeypatch.setattr(pc, "_serial_open", serial_open)
    plan = pc.PrecheckPlan(
        bound=_bound(
            {"bpod": "/dev/null", "pulsepal": "/dev/null", "scale": "/dev/ttyNOPE"}
        ),
        opened=frozenset({"bpod", "scale"}),
    )
    report = pc.run_prechecks(plan)
    rows = _by_device(report)
    # one open per port, whatever its roles; the run opens bpod and scale, not pulsepal
    assert opened == ["/dev/null", "/dev/ttyNOPE"]
    assert rows["pulsepal (pulsepal-1)"].detail == "/dev/null: same port as bpod"


def test_a_device_the_run_does_not_open_is_only_looked_for() -> None:
    plan = pc.PrecheckPlan(
        bound=_bound({"bpod": "/dev/null", "stage": "/dev/ttyMSWNOPE"}),
        opened=frozenset({"bpod"}),
    )
    rows = _by_device(
        pc.run_checks([c for c in pc.plan_checks(plan) if c.device.startswith("st")])
    )
    stage = rows["stage (stage-1)"]
    assert (stage.result, stage.required) == (pc.WARN, False)
    assert "no such device" in stage.detail


@pytest.mark.skipif(sys.platform == "win32", reason="ptys are POSIX")
def test_a_serial_port_is_opened_and_closed() -> None:
    master, slave = os.openpty()
    try:
        name = os.ttyname(slave)
        assert pc._serial_open(name) == (pc.OK, name)
    finally:
        os.close(master)
        os.close(slave)
    result, detail = pc._serial_open("/dev/ttyMSWNOPE")
    assert result == pc.FAIL and "no such device" in detail


def test_open_ephys_is_required_when_the_run_attaches(server) -> None:
    address, handler = server
    handler.routes["/api/status"] = (200, {"mode": "IDLE"})
    closed = f"127.0.0.1:{_closed_port()}"
    for attach, required in ((True, True), (False, False), (None, True)):
        checks = pc._service_checks({"openephys": {"url": closed}}, attach, False)
        (check,) = checks
        assert check.required is required
    (check,) = pc._service_checks({"openephys": {"url": address}}, True, False)
    result, detail = check.run()
    assert result == pc.OK and detail.endswith("answers, mode IDLE")
    (check,) = pc._service_checks({"openephys": {"url": closed}}, False, False)
    assert pc.run_checks([check]).results[0].result == pc.WARN
    # a simulated run neither attaches nor asks for the status
    for attach in (True, False, None):
        (check,) = pc._service_checks({"openephys": {"url": closed}}, attach, True)
        assert check.run() == (pc.SIMULATED, "not contacted")


def test_a_simulated_run_contacts_a_service_only_with_push(monkeypatch) -> None:
    def contacted(url: str) -> tuple[str, str]:
        raise AssertionError("contacted in a simulated run")

    monkeypatch.setattr(pc, "_tcp_connect", contacted)
    monkeypatch.setattr(pc, "_open_ephys", contacted)
    services = {"labwatch": {"url": "http://127.0.0.1:9"}, "openephys": {"url": "x"}}
    plan = pc.PrecheckPlan(
        bound=_bound(services=services), simulate=True, reach_services=False
    )
    rows = _by_device(pc.run_prechecks(plan))
    assert rows["labwatch"].result == pc.SIMULATED
    assert rows["labwatch"].detail == "not contacted (--push reaches it)"
    assert rows["openephys"].result == pc.SIMULATED
    reached: list[str] = []

    def connect(url: str) -> tuple[str, str]:
        reached.append(url)
        return pc.OK, ""

    monkeypatch.setattr(pc, "_tcp_connect", connect)
    rows = _by_device(pc.run_prechecks(dataclasses.replace(plan, reach_services=True)))
    assert (
        reached == ["http://127.0.0.1:9"] and rows["openephys"].result == pc.SIMULATED
    )


def test_a_service_with_an_address_is_optional() -> None:
    url = f"http://127.0.0.1:{_closed_port()}/"
    (check,) = pc._service_checks({"labwatch": {"url": url}, "x": {}}, False, False)
    result = pc.run_checks([check]).results[0]
    assert (result.device, result.check, result.result) == (
        "labwatch",
        "tcp connect",
        pc.WARN,
    )
    assert "unreachable" in result.detail


def test_a_reachable_service_passes() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert pc._tcp_connect(f"http://127.0.0.1:{port}") == (
            pc.OK,
            f"127.0.0.1:{port} reachable",
        )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://h:8876/api/v1", "http://h:8876/api/v1/agent/status"),
        ("http://h:8876//api/v1", "http://h:8876/api/v1/agent/status"),
        ("h:8876", "http://h:8876/api/v1/agent/status"),
        ("http://h:8876/api/v1/", "http://h:8876/api/v1/agent/status"),
    ],
)
def test_the_agent_status_url(url: str, expected: str) -> None:
    assert pc.agent_status_url(url) == expected


def test_a_camera_agent_is_asked_for_its_status_with_the_hosts_token(
    server, monkeypatch
) -> None:
    from msw_plugin_api.secrets import SecretValue

    address, handler = server
    monkeypatch.delenv("RCE_API_TOKEN", raising=False)
    handler.routes["/api/v1/agent/status"] = (200, {"status": {"camera": True}})
    url = f"http://{address}//api/v1"
    assert pc._agent_status(url, SecretValue("scratch"))[0] == pc.OK
    assert handler.seen[-1]["Authorization"] == "Bearer scratch"
    handler.routes["/api/v1/agent/status"] = (200, {"status": {"camera": False}})
    result, detail = pc._agent_status(url, None)
    assert result == pc.FAIL and "threads not running: ['camera']" in detail
    handler.routes["/api/v1/agent/status"] = (401, {})
    assert "token refused" in pc._agent_status(url, None)[1]
    closed = f"http://127.0.0.1:{_closed_port()}/api/v1"
    assert "unreachable" in pc._agent_status(closed, None)[1]


def test_camera_checks_follow_the_failure_policy(monkeypatch) -> None:
    monkeypatch.setattr(pc, "_camera_config", lambda g: (pc.OK, "configured"))
    group = CameraGroup(
        name="top",
        backend="rce",
        settings={"agents": {"a": {"url": f"127.0.0.1:{_closed_port()}"}}},
    )
    for policy, expected in (("raise", pc.FAIL), ("continue", pc.WARN)):
        plan = pc.PrecheckPlan(
            bound=_bound(), camera_groups=[group], camera_policy=policy
        )
        rows = _by_device(pc.run_prechecks(plan))
        assert rows["cameras top (rce)"].result == pc.OK
        assert rows["camera agent a"].result == expected


def test_the_data_dir_is_written_and_its_space_read(tmp_path, monkeypatch) -> None:
    target = tmp_path / "data" / "new"
    result, detail = pc._data_dir(str(target))
    assert result == pc.OK and target.is_dir() and not list(target.iterdir())
    usage = SimpleNamespace(total=0, used=0, free=int(5e9))
    monkeypatch.setattr(pc.shutil, "disk_usage", lambda p: usage)
    assert pc._data_dir(str(target))[0] == pc.WARN
    usage.free = int(0.5e9)
    result, detail = pc._data_dir(str(target))
    assert result == pc.FAIL and "below 1 GB" in detail


def test_secrets_are_listed_with_where_they_were_found() -> None:
    plan = pc.PrecheckPlan(bound=_bound(secrets={"lw_token": "host-env"}))
    (row,) = pc.run_prechecks(plan).results
    assert (row.device, row.result, row.detail) == (
        "secret lw_token",
        pc.OK,
        "from host-env",
    )


@pytest.mark.parametrize(
    ("settings", "device"),
    [
        ({}, None),
        ({"enable_sound": False}, None),
        ({"enable_sound": True}, pc.DEFAULT_SOUND_DEVICE),
        ({"reward_sound": {"enabled": False, "device": "card"}}, None),
        ({"reward_sound": {"enabled": True, "device": None}}, pc.DEFAULT_SOUND_DEVICE),
        ({"reward_sound": {"enabled": True, "device": "card"}}, "card"),
    ],
)
def test_the_sound_device_a_run_opens(settings: dict, device: str | None) -> None:
    assert pc.sound_device(settings) == device


def _fake_sound(monkeypatch, named: dict, default: dict | None) -> None:
    """Devices by name (find_sound_device) and PortAudio's default output."""
    import sys

    import murineshiftwork.logic.sounds as sounds

    def find(target_device=None, **_):
        hit = [(i, d) for i, d in named.items() if target_device in d["name"]]
        return hit[0] if hit else []

    def query_devices(kind=None):
        if default is None:
            raise RuntimeError("Error querying device -1")
        return default

    monkeypatch.setattr(sounds, "find_sound_device", find)
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(
            query_devices=query_devices, default=SimpleNamespace(device=(0, 7))
        ),
    )


def test_the_named_sound_device_passes(monkeypatch) -> None:
    _fake_sound(monkeypatch, {3: {"name": "card out"}}, {"name": "speakers"})
    assert pc._sound_device("card") == (pc.OK, "[3] card out")


def test_a_missing_sound_device_follows_the_runs_fallback_and_warns(
    monkeypatch,
) -> None:
    _fake_sound(monkeypatch, {5: {"name": "XONAR SOUND CARD"}}, {"name": "spk"})
    assert pc._sound_device("card") == (
        pc.WARN,
        "'card' not found; the run uses the fallback device [5] XONAR SOUND CARD",
    )
    _fake_sound(monkeypatch, {}, {"name": "speakers"})
    assert pc._sound_device("card") == (
        pc.WARN,
        "'card' not found; the run uses the default output [7] speakers",
    )


def test_only_a_host_without_an_output_device_fails(monkeypatch) -> None:
    _fake_sound(monkeypatch, {}, None)
    assert pc._sound_device("card") == (
        pc.FAIL,
        "no output device on this host (looked for 'card')",
    )


def test_the_precheck_and_the_run_pick_the_same_device(monkeypatch) -> None:
    from murineshiftwork.logic.sounds import resolve_output_device

    _fake_sound(monkeypatch, {}, {"name": "speakers"})
    found = resolve_output_device("card")
    assert (found.index, found.name, found.how) == (7, "speakers", "default")
    assert resolve_output_device("card", allow_default=False) is None


@pytest.mark.parametrize(
    ("uses", "devices", "expected"),
    [
        ({"sound": "spk"}, {"spk": {"device": "card"}}, "card"),
        ({"sound": "spk"}, {"spk": {}}, pc.DEFAULT_SOUND_DEVICE),
        ({}, {}, pc.DEFAULT_SOUND_DEVICE),
    ],
)
def test_without_a_device_in_the_settings_the_setups_is_checked(
    uses: dict, devices: dict, expected: str
) -> None:
    bound = SimpleNamespace(run=SimpleNamespace(uses=uses), devices=devices)
    assert pc.sound_device({"enable_sound": True}, bound) == expected
    assert pc.setup_sound_device(bound) == expected
    assert pc.uses_sound(bound) is bool(uses)


def test_the_table_prints_every_row(capsys) -> None:
    report = pc.run_checks(
        [
            pc.Check("bpod", "serial open", True, lambda: (pc.FAIL, "busy"), 1),
            pc.Check("labwatch", "tcp connect", False, lambda: (pc.OK, ""), 1),
        ]
    )
    pc.print_table(report)
    out = capsys.readouterr().out
    assert "bpod" in out and "busy" in out and "tcp connect (optional)" in out
    assert pc.summary(report) == "2 prechecks: 1 ok, 1 fail"


# ---------------------------------------------------------------- msw run


def _prepared(tmp_path, ports: dict[str, str]) -> Any:
    return SimpleNamespace(
        bound=_bound(ports),
        setup=SimpleNamespace(cameras=[]),
        prechecks=None,
    )


def test_a_failed_required_precheck_refuses_the_run(tmp_path) -> None:
    from murineshiftwork.cli.evaluate import run_prechecks_v3
    from murineshiftwork.logic.errors import RunRefusedError

    args = {"out_path": str(tmp_path / "data"), "camera_failure": "raise"}
    prepared = _prepared(tmp_path, {"bpod": "/dev/ttyMSWNOPE"})
    with pytest.raises(RunRefusedError, match=r"^prechecks failed: bpod \(bpod-1\)"):
        run_prechecks_v3(args, prepared, {})
    # --debug runs on, and the report is kept for run.json
    report = run_prechecks_v3({**args, "debug": True}, prepared, {})
    assert not report.ok and report.record()["checks"][0]["result"] == pc.FAIL
    # simulated: nothing opened, the run goes ahead
    report = run_prechecks_v3({**args, "simulate": True}, prepared, {})
    assert report.ok and report.simulated


def test_a_simulated_run_lists_its_host_attach_as_simulated(tmp_path) -> None:
    from murineshiftwork.cli.evaluate import run_prechecks_v3

    prepared = _prepared(tmp_path, {})
    prepared.bound.services = {"openephys": {"url": f"127.0.0.1:{_closed_port()}"}}
    args = {
        "out_path": str(tmp_path / "data"),
        "simulate": True,
        "host_flag": "openephys",
        "force_standalone": True,
    }
    report = run_prechecks_v3(args, prepared, {})
    rows = _by_device(report)
    assert rows["openephys"].result == pc.SIMULATED
    # a real run with --force-standalone only warns when Open Ephys does not answer
    args.update(simulate=False)
    rows = _by_device(run_prechecks_v3(args, prepared, {}))
    assert (rows["openephys"].result, rows["openephys"].required) == (pc.WARN, False)


def test_a_substance_mismatch_is_an_optional_warning_row() -> None:
    bound = _bound()
    bound.substance_mismatches = ("port 1: rewards 'sucrose', but valve 1 was ...",)
    report = pc.run_prechecks(pc.PrecheckPlan(bound=bound))
    (row,) = report.results
    assert (row.device, row.result, row.required) == ("port 1", pc.WARN, False)
    assert report.ok
    assert report.record()["checks"][0]["detail"].startswith("port 1: rewards")


def test_a_check_that_never_returns_does_not_keep_msw_from_exiting() -> None:
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(
        """
        import threading
        from murineshiftwork.logic import prechecks as pc

        def forever():
            threading.Event().wait()

        report = pc.run_checks(
            [
                pc.Check("bpod", "serial open", True, forever, 0.3),
                pc.Check("data dir", "write", True, lambda: (pc.OK, ""), 1.0),
            ]
        )
        print([(r.device, r.result, r.detail) for r in report.results])
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert "('bpod', 'fail', 'no answer within 0.3 s')" in done.stdout
    assert "('data dir', 'ok', '')" in done.stdout


def test_hanging_checks_do_not_delay_the_others() -> None:
    hang = threading.Event()
    checks = [
        pc.Check(f"h{i}", "x", True, lambda: (hang.wait(), (pc.OK, ""))[1], 0.3)
        for i in range(12)
    ]
    started = time.monotonic()
    report = pc.run_checks(checks)
    hang.set()
    assert time.monotonic() - started < 2.0
    assert {r.result for r in report.results} == {pc.FAIL}
