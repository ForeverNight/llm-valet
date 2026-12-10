"""Per-product service profiles. Platform modules stay product-agnostic."""

from __future__ import annotations

import sys

from svcmgr.base import PlatformBackend, ServiceController, ServiceProfile


def backend_for(platform: str | None = None) -> PlatformBackend:
    """Return the backend for platform. Defaults to this machine."""
    selected = sys.platform if platform is None else platform
    if selected == "darwin":
        import svcmgr.macos as macos

        return macos.Backend()
    if selected == "linux":
        import svcmgr.linux as linux

        return linux.Backend()
    if selected == "win32":
        import svcmgr.windows as windows

        return windows.Backend()
    raise ValueError(f"unsupported platform: {selected}")


def legacy_controller(platform: str) -> ServiceController:
    """Ollama controller used by the historical start_service/stop_service shims."""
    from svcmgr.profiles.ollama import OllamaProfile

    return ServiceController(backend_for(platform), OllamaProfile(platform))


def controller_for(profile: ServiceProfile, platform: str | None = None) -> ServiceController:
    return ServiceController(backend_for(platform), profile)
