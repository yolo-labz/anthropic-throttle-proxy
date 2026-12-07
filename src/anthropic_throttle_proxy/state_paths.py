"""One rule for this process's own optional state files.

Every optional state file follows the same shape: an environment variable that
wins when set, ``off`` / ``0`` / empty to disable it, and otherwise a file under
``$XDG_STATE_HOME/anthropic-throttle-proxy``. Keeping the rule in one place stops
a disabled recorder and a disabled history ring from reading differently.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["env_state_path"]


def env_state_path(env: str, filename: str) -> Path | None:
    """``env`` wins; ``off``, ``0`` or empty disables; otherwise the XDG state dir."""
    raw = os.environ.get(env)
    if raw is not None:
        raw = raw.strip()
        return None if raw in ("", "off", "0") else Path(os.path.expanduser(raw))
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "anthropic-throttle-proxy" / filename
