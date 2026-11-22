"""Limits and breakers (docs/50 section 6, docs/20 section 12)."""

from __future__ import annotations

from typing import Any

from hub.limits.manager import Limits

__all__ = ["Limits", "get_limits"]


def get_limits(app_state: Any) -> Limits:
    """The app-wide Limits; created lazily so apps that never wired it still work."""
    limits = getattr(app_state, "limits", None)
    if limits is None:
        limits = app_state.limits = Limits()
    return limits
