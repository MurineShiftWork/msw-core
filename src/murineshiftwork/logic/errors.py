"""Errors a task or the framework raises to refuse a run the operator can fix."""

from __future__ import annotations


class RunRefusedError(ValueError):
    """The run cannot go ahead as configured, for a reason the operator can fix
    (a missing calibration, a setting the setup cannot serve).

    Raise it before the session starts, with a message that names the cause and the
    fix. ``msw run`` prints it as one line and exits 1, without a traceback; the
    traceback stays in the central log at debug level. A subclass of ``ValueError``,
    so callers that caught the ``ValueError`` a task raised before still catch it.
    """


class SetupFileMissingError(RunRefusedError, FileNotFoundError):
    """The run names a setup the config dir has no file for (still a
    ``FileNotFoundError`` for callers that caught one)."""


class HostAttachError(RunRefusedError, RuntimeError):
    """``--host`` could not attach, so the run's session paths are unknown (still a
    ``RuntimeError`` for callers that caught one)."""


class MissingPackageError(RunRefusedError, ImportError):
    """A package the run needs is not installed in this environment."""
