"""How a run ended, as its exit code and as the session YAML's ``outcome`` block.

One function decides both, so the record a post-task hook pushes (labwatch) and
the code ``msw run`` exits with cannot disagree. The record is written when the
cameras have stopped and before the post-task hooks; a hook that fails afterwards
makes ``msw run`` exit 1 without changing the record.

Exit codes: 0 ok; ``EXIT_PARTIAL_CAMERAS`` (4) some camera recorded and another
requested one did not; ``EXIT_DEGRADED`` (3) the run asked for video and no camera
recorded; ``EXIT_STOPPED`` the operator ended the run, whatever the cameras did.
"""

from __future__ import annotations

from typing import Any

#: ``msw run`` exit code: the task completed, but recorded no camera although it
#: asked for video (``camera_failure: continue`` let it go on, or every camera failed
#: after it started)
EXIT_DEGRADED = 3

#: ``msw run`` exit code: the task completed with video, but some requested camera
#: did not record, or its recording failed at the stop, while at least one did
EXIT_PARTIAL_CAMERAS = 4

#: ``msw run`` exit code: the operator ended the run (Ctrl-C), wherever it landed:
#: before the task started, during it or during the shutdown. It takes precedence
#: over 3 and 4; the camera record and the log keep the camera outcome.
EXIT_STOPPED = 130


def run_outcome(ctx: Any, camera_groups: Any, *, stopped: bool) -> dict[str, Any]:
    """``{exit_code, result, cameras: {policy, recorded, lost, degraded}}`` of this run.

    ``result`` is ``ok``, ``stopped``, ``partial_cameras`` or ``degraded``.
    ``cameras.lost``: cameras that did not record, or whose recording failed at the
    stop. ``cameras.degraded``: recorded cameras with gaps (a subset of
    ``recorded``); they do not change the exit code or the result.
    The run asked for video when the task setting ``record_video`` is on or a
    camera session of the run holds a ``with_video`` group.
    """
    from murineshiftwork.hardware.camera.session import (
        run_degraded_cameras,
        run_lost_cameras,
        run_recorded_cameras,
        run_requested_video,
    )

    policy = getattr(ctx, "camera_failure", "") or "raise"
    lost = run_lost_cameras()
    cameras = {
        "policy": policy,
        "recorded": run_recorded_cameras(),
        "lost": lost,
        "degraded": run_degraded_cameras(),
    }

    def out(code: int, result: str) -> dict[str, Any]:
        return {"exit_code": code, "result": result, "cameras": cameras}

    if stopped:
        return out(EXIT_STOPPED, "stopped")
    settings = getattr(ctx, "task_settings", None) or {}
    if getattr(ctx, "simulate", False) or not camera_groups:
        return out(0, "ok")
    if not (settings.get("record_video") or run_requested_video()):
        return out(0, "ok")
    if cameras["recorded"]:
        return out(EXIT_PARTIAL_CAMERAS, "partial_cameras") if lost else out(0, "ok")
    return out(EXIT_DEGRADED, "degraded")
