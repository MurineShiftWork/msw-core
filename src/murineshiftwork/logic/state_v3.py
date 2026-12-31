"""State a schema 3 run changes: subject state and valve calibrations.

A schema 3 run never writes config. While it runs, every change a task makes to
state goes through a :class:`StateRecorder`: it becomes a ``StateUpdate`` appended
to the session's ``<base>.msw.state.jsonl`` (synced line by line, so a crash keeps
what was recorded). When the session ends, :meth:`StateRecorder.finish` applies the
run's updates where the run's ``state_write`` says:

- ``tree``: to the config tree through the files connector, under ``state/.lock``:
  subject state into the ``state/`` file holding the subject
  (``state/<subject_id>.yaml`` when none does), calibrations to ``state/machines.<machine>.yaml``. Each update
  names the revision the run started from, so state from an ``-f`` file based on an
  older revision than the tree's gives conflicts, recorded, never silent overwrites.
- ``return``: nothing is written on disk. The updates are applied to the state the
  run was resolved with (:func:`~murineshiftwork.output.run_state.returned_state`)
  and the result, the subject's whole state document with its new revision and the
  calibrations the run set, goes into the session YAML's ``state_return``. The
  requester stores it and submits it with the next run.

What applying did (applied, conflicts, not applied) goes into the session YAML's
``state_apply`` either way.

Tasks keep calling the v2 functions (``save_subject_task_state``,
``load_subject_config``, ``update_valve_calibration``). While a recorder is active
in the process (one run per process), those functions hand their call to it instead
of touching files, so a task needs no change to run from a schema 3 config:

- **Subject state.** Tasks name the subject by its folder name (what they receive as
  ``subject``); the recorder takes it, or the key, and records under the key.
  ``save_subject_task_state(.., task, {key: value})`` becomes a
  ``merge`` at ``/state/tasks/<task>/<key>``, with the value the run started from as
  ``before`` and the resolved run's ``state_revision`` as ``basis``. A load during
  the run returns the run's starting state with its own saves merged in, as the v2
  file would have shown.
- **Calibrations.** ``update_valve_calibration`` becomes a ``set`` of the whole valve
  calibration at ``/valves/<n>/calibration`` of the run's box: the points, the fit
  stored with its hash (``stored_fit.fit_record``), the substance of the port's
  reward, ``measured_at`` with its zone and ``provenance: {source: procedure,
  run_id}``. The v2 quality check and its ``force`` override apply unchanged.

**Simulated runs** (``--simulate``) record their updates like any run, so the path is
exercised, but never apply them: a simulated session must not move a real subject's
level or a valve's calibration. ``state_apply`` reports every update as not applied,
with the reason. This differs from v2 on purpose: v2 simulated runs wrote state.

Applying at the end, not per save, is the design of the state records: the run's
updates are one batch, decided once per path against the state the run started
from (``output/state_apply.py``).
"""

from __future__ import annotations

import copy
import logging
import threading
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)

_ACTIVE: StateRecorder | None = None
_LOCK = threading.Lock()


def active_recorder() -> StateRecorder | None:
    """The recorder of the schema 3 run in this process, if any."""
    return _ACTIVE


class StateRecorder:
    """Records one schema 3 run's state changes and applies them at its end.

    It is active from the moment the run is prepared (a task reads its state before
    the session folder exists) and attached to the session folder once that exists;
    an update made before then is written to ``state.jsonl`` on attach.

    Args:
        prepared: the run (``run_v3.PreparedRun``).
        started_at: the run's start, with its zone (orders conflicting runs).
    """

    def __init__(self, prepared: Any, *, started_at: datetime | None = None) -> None:
        run = prepared.run
        self.run_id = str(run.run_id)
        self.subject = _name(run.subject)
        self.task = _name(run.task) or _name(run.procedure)
        self.setup = _name(run.setup)
        self.machine = run.machine.name
        self.box = (run.uses or {}).get("box") or ""
        self.basis = run.state_revision
        self.started_at = started_at or datetime.now(UTC).astimezone()
        from murineshiftwork.config.frozen import thaw

        # plain dicts and lists, as v2 loaded them: a task may change what it loads
        self._start = thaw(dict(run.state or {}))
        self._current = copy.deepcopy(self._start)
        self._box = copy.deepcopy(prepared.bound.boxes.get(self.box) or {})
        self._updates: list[Any] = []
        self._lock = threading.Lock()
        self._finished = False
        self._config_root = prepared.config_root or None
        self.state_write = getattr(prepared, "state_write", None) or (
            "tree" if self._config_root else "return"
        )
        self._document = getattr(prepared, "document", None)
        #: the names a task may give the subject: its key, and its folder name,
        #: which tasks receive as ``subject``
        self.subject_names = {self.subject} if self.subject else set()
        subjects = getattr(self._document, "subjects", None) or {}
        run = getattr(prepared, "run", None)
        if self.subject in subjects and getattr(run, "namespace", None) is not None:
            from murineshiftwork.config import subject_dir_of

            from murineshiftwork.logic.run_v3 import namespace_of_run

            self.subject_names.add(
                subject_dir_of(
                    self.subject,
                    subjects[self.subject].identity,
                    namespace_of_run(run),
                )
            )
        self.simulated = bool(getattr(prepared.bound, "simulated", False))
        self.connector: Any = None
        #: the session YAML's ``state_return`` (``state_write: return``), once finished
        self.returned: dict[str, Any] | None = None
        #: why the last calibration was not recorded ("" when it was)
        self.last_refusal = ""

    # -- lifecycle -----------------------------------------------------------

    def activate(self) -> None:
        """Route this process's state writes to this recorder."""
        global _ACTIVE
        with _LOCK:
            if _ACTIVE is not None and _ACTIVE is not self:
                raise RuntimeError("another schema 3 run is recording state")
            _ACTIVE = self

    def attach(self, session_dir: str, basename: str) -> None:
        """Write the run's ``state.jsonl`` in the session folder from now on."""
        from murineshiftwork.output import FilesConnector

        with self._lock:
            if self.connector is not None:
                return
            self.connector = FilesConnector(
                session_dir, basename, config_root=self._config_root
            )
            for update in self._updates:
                self.connector.record_state(update)

    def finish(self) -> dict[str, Any]:
        """Apply the recorded updates once; return the ``state_apply`` record."""
        global _ACTIVE
        with _LOCK:
            if _ACTIVE is self:
                _ACTIVE = None
        with self._lock:
            if self._finished:
                return {}
            self._finished = True
            updates = list(self._updates)
        if self.state_write == "return":
            return self._return(updates)
        if not updates:
            return {}
        if self.simulated:
            return self._simulated(updates).model_dump(mode="json")
        if self.connector is None:
            log.error(
                "%d schema 3 state update(s) made before the session existed were "
                "not applied",
                len(updates),
            )
            return {}
        result = self.connector.apply_state(
            updates, run_id=self.run_id, started_at=self.started_at
        )
        for conflict in result.conflicts:
            log.warning(
                "state %s: another run changed it too; kept the value of run %s",
                conflict.path,
                conflict.kept_run,
            )
        for item in result.not_applied:
            log.warning(
                "state update %s not applied: %s", item.update_uuid, item.reason
            )
        log.info(
            "Schema 3 state: %d of %d update(s) applied to %s",
            len(result.applied),
            len(updates),
            self.connector.config_root,
        )
        return result.model_dump(mode="json")

    def _simulated(self, updates: list[Any]) -> Any:
        from murineshiftwork.session_model.state import NotApplied, StateApply

        log.info(
            "Schema 3 state: %d update(s) recorded, not applied (simulated run)",
            len(updates),
        )
        return StateApply(
            not_applied=[
                NotApplied(update_uuid=u.update_uuid, reason="simulated run")
                for u in updates
            ]
        )

    def _return(self, updates: list[Any]) -> dict[str, Any]:
        """``state_write: return``: apply to the run's own state, write nothing on
        disk; :attr:`returned` holds the state document and its revision. A
        simulated run returns the state it started from, every update not applied."""
        from murineshiftwork.output.run_state import returned_state

        if self._document is None or (not self.subject and not updates):
            return {}
        result = returned_state(
            self._document,
            [] if self.simulated else updates,
            subject=self.subject or None,
            basis=self.basis,
            run_id=self.run_id,
            started_at=self.started_at,
        )
        if self.simulated:
            result = result.model_copy(update={"apply": self._simulated(updates)})
        self.returned = result.model_dump(mode="json", exclude={"apply"})
        log.info(
            "Schema 3 state: %d of %d update(s) applied to the returned state "
            "(revision %s); nothing written on disk",
            len(result.apply.applied),
            len(updates),
            (result.revision or "-")[:12],
        )
        return result.apply.model_dump(mode="json") if updates else {}

    def failure_record(self, exc: BaseException) -> dict[str, Any]:
        """The ``state_apply`` record of an apply that raised: the error, how many
        updates are left unapplied, and the file in the session folder that holds
        them."""
        lines = str(exc).strip().splitlines()
        record: dict[str, Any] = {
            "error": f"{type(exc).__name__}: {lines[0]}"
            if lines
            else type(exc).__name__,
            "pending": len(self._updates),
        }
        if self.connector is not None:
            record["file"] = self.connector.files["state"]
        return record

    # -- subject state -------------------------------------------------------

    def task_state(self, task: str) -> dict[str, Any]:
        """The task's state as this run sees it: its start, plus its own saves."""
        from murineshiftwork.config.frozen import thaw

        if task != self.task:
            return {}
        with self._lock:
            return thaw(self._current)

    def save_task_state(self, subject: str, task: str, state: dict[str, Any]) -> None:
        """Record a v2 ``task_state`` deep merge as one update per top-level key.

        Raises:
            ValueError: a subject or task other than the run's.
        """
        from murineshiftwork.logic.config import deep_merge

        if subject not in self.subject_names or task != self.task:
            raise ValueError(
                f"state for {subject}/{task} in the run of {self.subject}/{self.task}"
            )
        with self._lock:
            for key, value in state.items():
                self._record(
                    {"kind": "subject", "name": self.subject},
                    f"/state/tasks/{_esc(task)}/{_esc(key)}",
                    "merge" if isinstance(value, dict) else "set",
                    value,
                    self._start.get(key),
                )
            self._current = deep_merge(self._current, state)

    # -- calibrations --------------------------------------------------------

    def save_valve_calibration(
        self, setup: str, valve: int | str, calibration: Any, force: bool = False
    ) -> bool:
        """Record a v2 ``ValveCalibration`` as the valve's schema 3 calibration.

        Returns False, recording nothing, when the quality check fails without
        ``force`` (as the v2 writer), or when schema 3 refuses the calibration
        (``force`` cannot override that). ``last_refusal`` then says why.

        Raises:
            ValueError: another setup than the run's, a run without a box, or a
                valve the box does not have.
        """
        if setup != self.setup:
            raise ValueError(
                f"calibration for setup {setup!r} in a run of {self.setup!r}"
            )
        if not self.box:
            raise ValueError(f"setup {setup!r} uses no box: nowhere to calibrate")
        key = str(valve)
        valves = {str(k): v for k, v in (self._box.get("valves") or {}).items()}
        if key not in valves:
            raise ValueError(f"box {self.box!r} has no valve {key}")
        self.last_refusal = ""
        ok, reason = calibration.check_quality()
        if not ok:
            if not force:
                log.error(
                    "Calibration for valve %s failed validation: %s; not recorded "
                    "(force to override)",
                    key,
                    reason,
                )
                self.last_refusal = f"valve {key}: {reason}"
                return False
            log.warning(
                "Calibration for valve %s failed validation (%s): recording it "
                "because force=True",
                key,
                reason,
            )
        value, refusal = self._calibration_record(key, calibration)
        if value is None:
            log.error(
                "Calibration not recorded, and force cannot override it: %s", refusal
            )
            self.last_refusal = refusal
            return False
        before = (valves[key] or {}).get("calibration")
        with self._lock:
            self._record(
                {"kind": "box", "name": self.box, "id": self.machine},
                f"/valves/{key}/calibration",
                "set",
                value,
                before,
            )
        log.info(
            "Recorded calibration of valve %s, box %s (%d points); applied at the end",
            key,
            self.box,
            len(calibration.points),
        )
        return True

    def _calibration_record(
        self, valve: str, calibration: Any
    ) -> tuple[dict[str, Any] | None, str]:
        """The valve's schema 3 calibration record, or None and why schema 3 refuses
        it (e.g. ``valve 1: volume at 0.01 s is -0.02 ul; schema 3 needs >= 0``)."""
        from murineshiftwork.components import ValveCalibration

        from murineshiftwork.logic.calibration.stored_fit import fit_record

        points = [[float(s), float(ul)] for s, ul in calibration.points]
        refusal = _point_refusal(points)
        if refusal:
            return None, f"valve {valve}: {refusal}"
        ports = {str(k): v for k, v in (self._box.get("ports") or {}).items()}
        reward = (ports.get(valve) or {}).get("reward") or {}
        try:
            fit = fit_record(points, calibration.fit_model)
        except ValueError as exc:  # stored without a fit; bind fits on read
            log.warning("valve %s: fit not stored (%s); fitted when used", valve, exc)
            fit = {"model": calibration.fit_model}
        try:
            record = ValveCalibration.from_pairs(
                points,
                substance=reward.get("substance") or "water",
                measured_at=_aware(calibration.updated),
                provenance={"source": "procedure", "run_id": self.run_id},
                fit=fit,
            )
        except ValueError as exc:  # pydantic's ValidationError included
            return None, f"valve {valve}: {_validation_reason(exc)}"
        return record.model_dump(mode="json", exclude_none=True), ""

    # -- records -------------------------------------------------------------

    def _record(
        self, target: dict[str, Any], path: str, op: str, value: Any, before: Any
    ) -> None:
        from murineshiftwork.session_model import StateUpdate

        update = StateUpdate(
            run_id=self.run_id,
            seq=len(self._updates),
            at=datetime.now(UTC).astimezone(),
            target=target,
            path=path,
            op=op,
            value=copy.deepcopy(value),
            basis=self.basis,
            before=copy.deepcopy(before),
        )
        if self.connector is not None:
            self.connector.record_state(update)
        self._updates.append(update)


def _point_refusal(points: list[list[float]]) -> str:
    """Why schema 3 refuses one of the ``[open_s, volume_ul]`` points; "" if none."""
    from murineshiftwork.components.calibration import CalibrationPoint
    from pydantic import ValidationError

    for open_s, volume_ul in points:
        try:
            CalibrationPoint(open_s=open_s, volume_ul=volume_ul)
        except ValidationError as exc:
            err = exc.errors(include_url=False)[0]
            bound = (err.get("ctx") or {}).get("ge")
            need = f"schema 3 needs >= {bound:g}" if bound is not None else err["msg"]
            if err["loc"] and err["loc"][0] == "volume_ul":
                return f"volume at {open_s:g} s is {volume_ul:g} ul; {need}"
            return f"open time of the point [{open_s:g}, {volume_ul:g}]: {need}"
    return ""


def _validation_reason(exc: ValueError) -> str:
    """One line from a (pydantic) validation error: each field and its message."""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            return "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'value'}: {e['msg']}"
                for e in errors(include_url=False)
            )
        except Exception:  # noqa: BLE001 - fall back to the text
            pass
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _name(ref: Any) -> str:
    """The name of an entity reference of the run (or the string itself)."""
    if ref is None:
        return ""
    return str(getattr(ref, "name", ref))


def _esc(token: Any) -> str:
    """A JSON pointer token (RFC 6901)."""
    return str(token).replace("~", "~0").replace("/", "~1")


def _aware(value: Any) -> datetime:
    """``updated`` of a v2 calibration as an aware time; now when absent."""
    if isinstance(value, datetime):
        moment = value
    elif value:
        moment = datetime.fromisoformat(str(value))
    else:
        moment = datetime.now(UTC)
    return moment if moment.tzinfo else moment.astimezone()
