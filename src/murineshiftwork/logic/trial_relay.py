"""Trial relay: the rig-side process that forwards session events to the log server.

One process per session, ``daemon=True`` so it dies with the task process:
  1. ``run()`` POSTs the session start payload to ``/ingest/{setup}/start``.
  2. It then reads the queue; each item is an opaque trial event the task put with
     ``put_nowait()`` (see ``TaskRunner.emit_trial``) and is POSTed to ``/ingest/{setup}/trial``
     as ``{"trial_data": event}``.
  3. It stops on ``None`` (put by ``TaskProcess.exit_safely``) or on a dict with
     ``__stop__=True`` (a task sentinel carrying a summary), after POSTing ``/ingest/{setup}/stop``.

Fire and forget: the task only ever does ``put_nowait()`` on a bounded queue, so a slow or down
server never blocks a trial. Every POST has a 0.5 s timeout; a failure is logged at DEBUG and the
event is dropped, never retried. The session UUID, when set, is merged into every payload, and the
bearer token, when set, is sent as ``Authorization: Bearer``.

Standard library only, so the rig needs nothing beyond this package to relay. The server side
(ingest endpoints and dashboard) is a separate install.

Where it sends (:func:`relay_target`):

- a schema 3 run (``--v3``): the bound service ``logagent``, ``url`` and ``token``,
  both from this host (host file ``services.logagent``, ``--host-set`` for the URL;
  the token as ``{secret: <name>}``). The v2 machine config is not read.
- a v2 run: the machine config's ``logagent_api_url`` and ``logagent_api_token`` (see
  ``machine_config.read_log_config``).

Either way the bearer token is not sent where it could leak: a redirect fails the
POST (urllib would resend it with the token to wherever the server points), and a
URL with a token over plain http to a host other than this one (``localhost`` or a
loopback address) starts no relay.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import multiprocessing
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: POST timeout per request, seconds. Short so the relay keeps up with the trial rate.
POST_TIMEOUT_S = 0.5

#: the schema 3 service (``machines.<m>.services.<name>``) the relay sends to
RELAY_SERVICE = "logagent"


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect fails the POST: urllib would resend it with the bearer token."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_RefuseRedirect)


@dataclass(frozen=True)
class RelayTarget:
    """Where the relay sends, and what named it (for the log)."""

    url: str
    token: str = field(default="", repr=False)
    source: str = ""


def is_local_host(host: str | None) -> bool:
    """``localhost`` exactly, or a loopback IP address (not a name that looks like one)."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def target_problem(url: str, token: str) -> str:
    """Why the relay may not send to ``url`` (with ``token``); empty when it may."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return f"invalid URL {url!r}: needs http:// or https:// and a host"
    if token and parts.scheme == "http" and not is_local_host(parts.hostname):
        return (
            f"{parts.hostname}: the token would go over plain http to another "
            "host; use https"
        )
    return ""


def relay_target(input_kwargs: Mapping[str, Any]) -> RelayTarget | None:
    """The relay's URL and token for a run, or None when it does not relay.

    A schema 3 run (``v3_prepared`` set) reads its bound ``logagent`` service only; a
    v2 run reads the v2 machine config. A target that would leak the token is
    logged and not used.
    """
    prepared = input_kwargs.get("v3_prepared")
    if prepared is not None:
        block = prepared.bound.secret_filled("services").get(RELAY_SERVICE) or {}
        url = str(block.get("url") or "")
        token = block.get("token") or ""
        token = token.reveal() if hasattr(token, "reveal") else str(token)
        source = f"bound services.{RELAY_SERVICE}"
    else:
        from murineshiftwork.logic.machine_config import read_log_config

        cfg = read_log_config()
        url = str(cfg.get("log_url") or "")
        token = str(cfg.get("log_bearer_token") or "")
        source = "machine config"
    if not url:
        return None
    problem = target_problem(url, token)
    if problem:
        logging.warning("Trial relay off (%s): %s", source, problem)
        return None
    return RelayTarget(url=url, token=token, source=source)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TrialRelay(multiprocessing.Process):
    def __init__(
        self,
        queue: multiprocessing.Queue,
        log_url: str,
        setup: str,
        session_start_payload: dict,
        session_uuid: str = "",
        bearer_token: str = "",
    ) -> None:
        super().__init__(daemon=True)
        self._queue = queue
        self._log_url = log_url.rstrip("/")
        self._setup = setup
        self._session_uuid = session_uuid
        self._bearer_token = bearer_token
        self._session_start_payload = session_start_payload

    def run(self) -> None:
        # Ctrl+C reaches every process in the console; the parent stops this one.
        from murineshiftwork.logic.interrupts import ignore_interrupts

        ignore_interrupts()
        from murineshiftwork.logic.parent_watch import exit_with_parent

        exit_with_parent("msw-trial-relay")
        problem = target_problem(self._log_url, self._bearer_token)
        if problem:
            logging.warning("Trial relay off: %s", problem)
            self._drain()
            return
        self._post("start", self._session_start_payload)
        while True:
            try:
                event = self._queue.get(block=True, timeout=5)
            except Exception:
                continue
            if event is None:
                self._post("stop", {"ended_at": _now_iso()})
                break
            if isinstance(event, dict) and event.get("__stop__"):
                summary = dict(event.get("summary", {}))
                summary["ended_at"] = _now_iso()
                self._post("stop", summary)
                break
            self._post("trial", {"trial_data": event})

    def _drain(self) -> None:
        """Take events until the stop, sending nothing, so the task's puts do not fill
        the queue."""
        while True:
            try:
                event = self._queue.get(block=True, timeout=5)
            except Exception:
                continue
            if event is None or (isinstance(event, dict) and event.get("__stop__")):
                return

    def _post(self, endpoint: str, payload: dict) -> None:
        url = f"{self._log_url}/ingest/{self._setup}/{endpoint}"
        if self._session_uuid:
            payload = {**payload, "session_uuid": self._session_uuid}
        data = json.dumps(payload, default=str).encode()
        headers = {"Content-Type": "application/json"}
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            _OPENER.open(req, timeout=POST_TIMEOUT_S)
        except Exception as exc:
            logging.debug("TrialRelay POST failed (%s): %s", endpoint, exc)
