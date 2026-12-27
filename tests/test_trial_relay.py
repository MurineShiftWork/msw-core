"""TrialRelay against a stub ingest server: endpoints, headers, payloads, timeouts, stop paths."""

from __future__ import annotations

import json
import multiprocessing
import queue
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import murineshiftwork.logic.trial_relay as relay_mod
from murineshiftwork.logic.task_process import TaskProcess
from murineshiftwork.logic.trial_relay import POST_TIMEOUT_S, TrialRelay


class _StubIngest:
    """A local HTTP server that records every POST (path, headers, JSON body)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, dict]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 (http.server API)
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                stub.requests.append((self.path, dict(self.headers), body))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self):  # noqa: N802 (http.server API)
                # what a followed redirect of a POST arrives as
                stub.requests.append((self.path, dict(self.headers), {}))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = _StubIngest()
    yield s
    s.close()


@pytest.fixture
def keep_sigint():
    # run() ignores SIGINT for its own process; restore pytest's handler after an in-process run
    previous = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, previous)


class _Opaque:
    def __str__(self) -> str:
        return "opaque"


def test_session_posts_start_trials_and_stop(stub, keep_sigint):
    q: queue.Queue = queue.Queue()
    for event in ({"trial_index": 0, "outcome": "hit"}, {"trial_index": 1}, None):
        q.put(event)
    relay = TrialRelay(
        q,
        stub.url + "/",
        setup="rig-a",
        session_start_payload={"subject": "m1", "task": "demo"},
        session_uuid="uuid-1",
        bearer_token="secret",
    )
    relay.run()

    paths = [r[0] for r in stub.requests]
    assert paths == [
        "/ingest/rig-a/start",
        "/ingest/rig-a/trial",
        "/ingest/rig-a/trial",
        "/ingest/rig-a/stop",
    ]
    for _, headers, _ in stub.requests:
        assert headers["Content-Type"] == "application/json"
        assert headers["Authorization"] == "Bearer secret"
    bodies = [r[2] for r in stub.requests]
    assert bodies[0] == {"subject": "m1", "task": "demo", "session_uuid": "uuid-1"}
    assert bodies[1] == {
        "trial_data": {"trial_index": 0, "outcome": "hit"},
        "session_uuid": "uuid-1",
    }
    assert bodies[2] == {"trial_data": {"trial_index": 1}, "session_uuid": "uuid-1"}
    assert set(bodies[3]) == {"ended_at", "session_uuid"}


def test_stop_sentinel_posts_summary_with_end_time(stub, keep_sigint):
    q: queue.Queue = queue.Queue()
    q.put({"__stop__": True, "summary": {"n_trials": 3}})
    TrialRelay(q, stub.url, "rig-a", {"subject": "m1"}).run()

    path, headers, body = stub.requests[-1]
    assert path == "/ingest/rig-a/stop"
    assert body["n_trials"] == 3
    assert "ended_at" in body
    # no token and no session uuid configured: neither is sent
    assert "Authorization" not in headers
    assert "session_uuid" not in body


def test_unserialisable_values_are_sent_as_strings(stub, keep_sigint):
    q: queue.Queue = queue.Queue()
    q.put({"value": _Opaque()})
    q.put(None)
    TrialRelay(q, stub.url, "rig-a", {}).run()
    assert stub.requests[1][2] == {"trial_data": {"value": "opaque"}}


def test_post_uses_short_timeout_and_swallows_errors(monkeypatch, keep_sigint):
    seen: list[float] = []

    def fail(req, timeout):
        seen.append(timeout)
        raise OSError("server down")

    monkeypatch.setattr(relay_mod._OPENER, "open", fail)
    q: queue.Queue = queue.Queue()
    q.put({"trial_index": 0})
    q.put(None)
    TrialRelay(q, "http://127.0.0.1:9", "rig-a", {}).run()  # must not raise
    assert POST_TIMEOUT_S == 0.5
    assert seen == [POST_TIMEOUT_S] * 3


def test_runs_as_a_daemon_process(stub):
    q = multiprocessing.Queue(maxsize=500)
    relay = TrialRelay(q, stub.url, "rig-a", {"subject": "m1"})
    assert relay.daemon is True
    relay.start()
    q.put_nowait({"trial_index": 0})
    q.put_nowait(None)
    relay.join(timeout=30)
    assert relay.exitcode == 0
    assert [r[0] for r in stub.requests] == [
        "/ingest/rig-a/start",
        "/ingest/rig-a/trial",
        "/ingest/rig-a/stop",
    ]


def test_task_process_starts_the_relay_when_a_server_is_configured(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config.read_log_config",
        lambda: {"log_url": "https://ingest.invalid", "log_bearer_token": "t"},
    )
    started: list[dict] = []

    class FakeRelay:
        def __init__(self, queue, log_url, **kwargs):
            started.append({"log_url": log_url, **kwargs})

        def start(self):
            pass

    monkeypatch.setattr(relay_mod, "TrialRelay", FakeRelay)
    tp = TaskProcess(
        serial_port_bpod=None,
        out_path=str(tmp_path / "data"),
        subject="_test_subject",
        task="demo_task",
        auto_init=False,
        auto_start=False,
        require_bpod=False,
    )
    tp._start_relay()
    assert started and started[0]["log_url"] == "https://ingest.invalid"
    assert started[0]["bearer_token"] == "t"
    assert tp.input_kwargs["relay_queue"] is tp._relay_queue
    tp.exit_safely()
    assert tp._relay_queue is None


def _never_reads(_q):
    import time

    time.sleep(60)


def test_exit_does_not_wait_for_a_stuck_relay(monkeypatch):
    import time

    import murineshiftwork.logic.task_process as tp_mod

    monkeypatch.setattr(tp_mod, "RELAY_STOP_TIMEOUT_S", 0.5)
    q = multiprocessing.Queue(maxsize=3)
    for i in range(3):
        q.put_nowait({"trial": i})  # full: the stop marker does not fit
    proc = multiprocessing.Process(target=_never_reads, args=(q,), daemon=True)
    proc.start()

    tp = TaskProcess.__new__(TaskProcess)
    tp._relay_queue, tp._relay_proc = q, proc
    t0 = time.monotonic()
    tp._stop_relay()

    assert time.monotonic() - t0 < 5
    assert not proc.is_alive()
    assert tp._relay_queue is None and tp._relay_proc is None


class _Redirect:
    """A local HTTP server answering every request with a 302 to ``location``."""

    def __init__(self, location: str) -> None:
        class Handler(BaseHTTPRequestHandler):
            def _redirect(self):
                self.send_response(302)
                self.send_header("Location", location + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET = _redirect  # noqa: N815 (http.server API)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_a_redirect_is_not_followed(stub, keep_sigint):
    redirect = _Redirect(stub.url)
    try:
        q: queue.Queue = queue.Queue()
        q.put({"trial_index": 0})
        q.put(None)
        TrialRelay(q, redirect.url, "rig-a", {}, bearer_token="secret").run()
    finally:
        redirect.close()
    assert stub.requests == []


def test_a_token_over_plain_http_to_another_host_is_not_sent(monkeypatch, keep_sigint):
    sent: list = []
    monkeypatch.setattr(relay_mod._OPENER, "open", lambda *a, **k: sent.append(a))
    q: queue.Queue = queue.Queue()
    q.put({"trial_index": 0})
    q.put(None)
    TrialRelay(q, "http://ingest.invalid", "rig-a", {}, bearer_token="t").run()
    assert sent == []
    q.put(None)
    TrialRelay(q, "http://ingest.invalid", "rig-a", {}).run()  # no token: sent
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("localhost", True),
        ("LOCALHOST", True),
        ("127.0.0.1", True),
        ("127.3.2.1", True),
        ("::1", True),
        ("127.example.org", False),
        ("localhost.example.org", False),
        ("10.0.0.1", False),
        ("", False),
        (None, False),
    ],
)
def test_is_local_host(host, local):
    assert relay_mod.is_local_host(host) is local


@pytest.mark.parametrize(
    ("url", "token", "problem"),
    [
        ("https://ingest.invalid", "t", ""),
        ("http://127.0.0.1:9", "t", ""),
        ("http://ingest.invalid", "", ""),
        ("http://ingest.invalid", "t", "plain http"),
        ("ftp://ingest.invalid", "", "invalid URL"),
        ("ingest.invalid", "", "invalid URL"),
    ],
)
def test_target_problem(url, token, problem):
    found = relay_mod.target_problem(url, token)
    assert (problem in found) if problem else found == ""


class _Secret:
    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value


def _prepared(services: dict):
    from types import SimpleNamespace

    bound = SimpleNamespace(secret_filled=lambda section: services)
    return SimpleNamespace(bound=bound)


def test_a_schema_3_run_relays_to_its_bound_service_only(monkeypatch):
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config.read_log_config",
        lambda: {"log_url": "https://v2.invalid", "log_bearer_token": "v2"},
    )
    target = relay_mod.relay_target(
        {
            "v3_prepared": _prepared(
                {"logagent": {"url": "https://lab.invalid", "token": _Secret("t3")}}
            )
        }
    )
    assert target is not None
    assert (target.url, target.token) == ("https://lab.invalid", "t3")
    assert "t3" not in repr(target)
    assert relay_mod.relay_target({"v3_prepared": _prepared({})}) is None
    v2 = relay_mod.relay_target({})
    assert v2 is not None and (v2.url, v2.token) == ("https://v2.invalid", "v2")


def test_relay_target_refuses_a_token_over_plain_http(caplog):
    prepared = _prepared(
        {"logagent": {"url": "http://lab.invalid", "token": _Secret("t3")}}
    )
    assert relay_mod.relay_target({"v3_prepared": prepared}) is None
    assert "plain http" in caplog.text


def test_the_v2_relay_config_is_not_read_during_a_schema_3_run(monkeypatch, tmp_path):
    from murineshiftwork.logic import machine_config, state_v3

    machine_file = tmp_path / "msw_machine.yaml"
    machine_file.write_text(
        "logagent_api_url: https://v2.invalid\nlogagent_api_token: v2\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(machine_config, "_MACHINE_CONFIG_FILE", machine_file)
    assert machine_config.read_log_config()["log_url"] == "https://v2.invalid"
    monkeypatch.setattr(state_v3, "_ACTIVE", object())
    assert machine_config.read_log_config() == {"log_url": "", "log_bearer_token": ""}


def test_task_process_relays_a_schema_3_run_to_its_bound_service(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "murineshiftwork.logic.machine_config.read_log_config",
        lambda: {"log_url": "https://v2.invalid", "log_bearer_token": "v2"},
    )
    started: list[dict] = []

    class FakeRelay:
        def __init__(self, queue, log_url, **kwargs):
            started.append({"log_url": log_url, **kwargs})

        def start(self):
            pass

    monkeypatch.setattr(relay_mod, "TrialRelay", FakeRelay)
    tp = TaskProcess(
        serial_port_bpod=None,
        out_path=str(tmp_path / "data"),
        subject="_test_subject",
        task="demo_task",
        auto_init=False,
        auto_start=False,
        require_bpod=False,
    )
    tp.input_kwargs["v3_prepared"] = _prepared(
        {"logagent": {"url": "https://lab.invalid", "token": _Secret("t3")}}
    )
    tp._start_relay()
    assert started[-1]["log_url"] == "https://lab.invalid"
    assert started[-1]["bearer_token"] == "t3"
    tp.exit_safely()
