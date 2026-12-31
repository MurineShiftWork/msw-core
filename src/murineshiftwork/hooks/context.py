"""HookContext: shared state passed to every hook method."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class HookContext:
    """Shared context passed to every hook method.

    Pre-hooks may write to ``task_settings``: changes are seen by the task.
    Post-hooks may read ``output`` populated by task or other post-hooks.
    Both may stash state in ``output`` for other hooks to consume.
    """

    subject: str
    task_name: str
    task_settings: dict
    session_paths: dict
    execution_config: Any | None = None
    output: dict = field(default_factory=dict)
    services: dict = field(default_factory=dict)
    """Schema 3: the bound services of the machine (endpoints from the host file)."""
    hooks_settings: dict = field(default_factory=dict)
    """Schema 3: each hook's own settings, by the hook class's dotted path."""
    hook_settings: dict = field(default_factory=dict)
    """The running hook's own settings; set before each hook is called."""
    simulate: bool = False
    """The run is simulated (``--simulate``): no real device was used. Hooks still
    run, but get no ``services`` unless the operator passed ``--push``; one that
    reports the session elsewhere then marks it as simulated."""

    def enter(self, hook: Any) -> None:
        """Make ``hook_settings`` the settings of ``hook``."""
        cls = type(hook)
        self.hook_settings = dict(
            self.hooks_settings.get(f"{cls.__module__}.{cls.__qualname__}") or {}
        )
