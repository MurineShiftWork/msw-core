"""List the joined host recording in the run's own session manifest.

A run started with ``--host`` files its acquisition into a recording that another
program started and stops (``oe-remote record`` for Open Ephys). That program
writes its own session manifest wherever it runs, often on another machine, so
the rig's manifest would not list the recording. The run therefore records it as
an observer: an entry without a status of its own, plus one observation per run
(who saw it, from when, until when, and what the host said at the end).

All of it is best-effort. Bookkeeping never fails a run.
"""

from __future__ import annotations

import logging
import socket
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_OE_TYPES = ("openephys", "open_ephys", "open-ephys")


def host_target(session_type: str, url: str) -> dict[str, str]:
    """What the run needs to ask the host again at the end."""
    return {"type": session_type, "url": url}


def _extra(info: Any) -> dict:
    return dict(getattr(info, "extra", None) or {})


def peer_basename(info: Any) -> str:
    """Basename of the host's recording, as its owner registers it.

    The recording's own name when the host reports one (``acquisition_basename``,
    or ``oe_session_name`` for Open Ephys), else the host session name.
    """
    extra = _extra(info)
    return str(
        extra.get("acquisition_basename")
        or extra.get("oe_session_name")
        or info.session_name
    )


def _peer_keys(info: Any, url: str) -> dict[str, str]:
    extra = _extra(info)
    parts = [
        str(getattr(info, "parent_directory", "") or "").rstrip("/\\"),
        str(getattr(info, "subject", "") or ""),
        str(info.session_name),
        str(extra.get("oe_session_name") or ""),
    ]
    keys = {
        "backend": str(getattr(info, "backend", "") or ""),
        "location": "remote",
        "host": url,
        "path": "/".join(p for p in parts if p),
    }
    return {k: v for k, v in keys.items() if v}


def observe_host(container: str | Path, info: Any, observer: str, url: str) -> None:
    """Add the host recording to the container's session manifest as observed."""
    try:
        from murineshiftwork.namespace.manifest import observe_acquisition_in_session

        observe_acquisition_in_session(
            container,
            peer_basename(info),
            observer=observer,
            host=socket.gethostname(),
            extra=_peer_keys(info, url),
        )
    except Exception:  # noqa: BLE001 - never let bookkeeping break a run
        log.warning(
            "could not list the host recording in session_manifest.yaml",
            exc_info=True,
        )


def _observed_status(info: Any, target: dict[str, str]) -> str:
    """Ask the host whether it still records ``info``'s recording."""
    from murineshiftwork.hardware.host_session import make_host_session

    kwargs: dict[str, Any] = {"url": target["url"]} if target.get("url") else {}
    if target.get("type", "").lower() in _OE_TYPES:
        # read the GUI state whatever it is; attaching for a run needs RECORD
        kwargs["require_recording"] = False
    client = make_host_session(target["type"], **kwargs)
    subject = getattr(info, "subject", "") or ""
    try:
        now = client.attach(subject=subject) if subject else client.attach()
    except TypeError:
        now = client.attach()
    if now is None:
        return "unknown"
    if (
        peer_basename(now) != peer_basename(info)
        or now.session_name != info.session_name
    ):
        return "stopped"
    extra = _extra(now)
    recording = extra.get("recording")
    if recording is None:
        recording = str(extra.get("status", "")).upper() == "RECORD"
    return "recording" if recording else "stopped"


def end_host_observation(
    container: str | Path, info: Any, observer: str, target: dict[str, str] | None
) -> None:
    """Close the run's observation with what the host says now."""
    try:
        from murineshiftwork.namespace.manifest import end_observation_in_session

        status = "unknown"
        if target and target.get("type"):
            try:
                status = _observed_status(info, target)
            except Exception:  # noqa: BLE001 - an unreachable host is "unknown"
                log.debug("could not ask the host at the end of the run", exc_info=True)
        end_observation_in_session(
            container, peer_basename(info), observer=observer, observed_status=status
        )
    except Exception:  # noqa: BLE001 - never let bookkeeping break a run
        log.warning(
            "could not close the host observation in session_manifest.yaml",
            exc_info=True,
        )
