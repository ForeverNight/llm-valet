"""Ollama service identity. Detection order matches the historical platform modules."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

from svcmgr.base import (
    AppUnit,
    LaunchdUnit,
    ServiceController,
    SpawnRequest,
    SystemdUserUnit,
    Unit,
    WindowsService,
)

logger = logging.getLogger(__name__)

_APP_BUNDLE = Path("/Applications/Ollama.app")
_BREW_VARIANTS = [
    (
        "homebrew.mxcl.ollama",
        Path("~/Library/LaunchAgents/homebrew.mxcl.ollama.plist").expanduser(),
    ),
    ("com.ollama.ollama", Path("~/Library/LaunchAgents/com.ollama.ollama.plist").expanduser()),
]

_OLLAMA_BINARY = "ollama"
_LINUX_UNIT = "ollama.service"
_LINUX_PATHS = [
    Path("/usr/local/bin/ollama"),
    Path("/usr/bin/ollama"),
    Path(os.path.expanduser("~/.local/bin/ollama")),
]

_LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", "~")).expanduser()
_OLLAMA_EXE = _LOCALAPPDATA / "Programs" / "Ollama" / "ollama.exe"
_WINDOWS_SERVICE = "Ollama"


class OllamaProfile:
    """Which Ollama install this machine has. The backend performs the OS call."""

    name = "ollama"

    def __init__(self, platform: str) -> None:
        self._platform = platform

    def prepare_start(self) -> None:
        return None

    def unit(self) -> Unit | None:
        if self._platform == "darwin":
            return _macos_unit()
        if self._platform == "linux":
            return SystemdUserUnit(_LINUX_UNIT)
        if self._platform == "win32":
            return WindowsService(_WINDOWS_SERVICE)
        return None

    def spawn_request(self) -> SpawnRequest | None:
        if self._platform == "linux":
            binary = _linux_binary()
            if binary is None:
                logger.error("ollama binary not found in PATH or known locations — cannot start")
                return None
            return SpawnRequest(argv=(str(binary), "serve"), env_overlay={})
        if self._platform == "win32":
            binary = _windows_binary()
            if binary is None:
                logger.error("ollama.exe not found — cannot start service")
                return None
            return SpawnRequest(argv=(str(binary),), env_overlay={})
        if self._platform == "darwin" and _macos_unit() is None:
            logger.error("Ollama not found — cannot start service")
        return None

    def unmanaged_stop_ok(self) -> bool:
        if self._platform == "darwin":
            logger.warning("Ollama not found — stop_service is a no-op")
            return True
        if self._platform == "linux":
            logger.info(
                "linux svcmgr: no user-level systemd unit found — "
                "psutil fallback will handle stop"
            )
            return False
        if self._platform == "win32":
            logger.info(
                "windows svcmgr: no Ollama Windows Service found — "
                "psutil fallback will handle stop"
            )
            return False
        return False

    def installed(self) -> bool:
        if self._platform == "darwin":
            return _macos_unit() is not None
        if self._platform == "linux":
            return _linux_binary() is not None
        if self._platform == "win32":
            return _windows_binary() is not None
        return False


def build_controller() -> ServiceController | None:
    """Controller for this machine, or None when the platform has no backend."""
    if sys.platform not in {"darwin", "linux", "win32"}:
        return None
    from svcmgr.profiles import legacy_controller

    return legacy_controller(sys.platform)


def _macos_unit() -> Unit | None:
    # App wins when both an app bundle and a brew plist are present.
    if _APP_BUNDLE.is_dir():
        return AppUnit("Ollama", _APP_BUNDLE / "Contents" / "MacOS" / "Ollama")
    for label, plist in _BREW_VARIANTS:
        if plist.is_file():
            return LaunchdUnit(label, plist)
    return None


def _linux_binary() -> Path | None:
    found = shutil.which(_OLLAMA_BINARY)
    if found:
        return Path(found)
    for candidate in _LINUX_PATHS:
        if candidate.is_file():
            return candidate
    return None


def _windows_binary() -> Path | None:
    if _OLLAMA_EXE.is_file():
        return _OLLAMA_EXE
    found = shutil.which(_OLLAMA_BINARY)
    if found:
        return Path(found)
    return None
