"""User-level service control. Providers depend on a profile, not on a platform module."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from svcmgr.base import ServiceController, ServiceProfile


def controller_for(profile: ServiceProfile, platform: str | None = None) -> ServiceController:
    from svcmgr.profiles import controller_for as _controller_for

    return _controller_for(profile, platform)
