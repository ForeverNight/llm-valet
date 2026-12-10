"""Service identities and the controller providers call.

Backends understand operating-system mechanisms. Profiles understand one product.
A new provider adds a profile. It edits a backend only when the OS mechanism is new.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppUnit:
    """macOS menu-bar app. The executable is Bundle.app/Contents/MacOS/<name>."""

    app_name: str
    exe: Path


@dataclass(frozen=True)
class LaunchdUnit:
    label: str
    plist: Path


@dataclass(frozen=True)
class SystemdUserUnit:
    name: str


@dataclass(frozen=True)
class WindowsService:
    """An existing service. Backends never create one."""

    name: str


Unit = AppUnit | LaunchdUnit | SystemdUserUnit | WindowsService


@dataclass(frozen=True)
class SpawnRequest:
    """argv is passed with shell=False. env_overlay may hold secrets and is never logged."""

    argv: tuple[str, ...]
    env_overlay: Mapping[str, str]


class PlatformBackend(Protocol):
    def unit_exists(self, unit: Unit) -> bool: ...

    def start_unit(self, unit: Unit) -> bool: ...

    def stop_unit(self, unit: Unit) -> bool: ...

    def spawn(self, request: SpawnRequest) -> int | None: ...


class ServiceProfile(Protocol):
    name: str

    def prepare_start(self) -> None:
        """Hook before existence is checked. The default is to do nothing."""

    def unit(self) -> Unit | None:
        """Candidate unit. None means the OS manager has nothing to own."""

    def spawn_request(self) -> SpawnRequest | None:
        """None means this profile has no detached-process fallback."""

    def unmanaged_stop_ok(self) -> bool:
        """stop() result when no unit is managed. False lets the caller signal."""

    def installed(self) -> bool: ...


class ServiceController:
    """Start and stop through a unit when one exists. Never signal a process."""

    def __init__(self, backend: PlatformBackend, profile: ServiceProfile) -> None:
        self._backend = backend
        self._profile = profile
        self.spawned_pid: int | None = None

    def start(self) -> bool:
        self._profile.prepare_start()
        unit = self._profile.unit()
        if unit is not None and self._backend.unit_exists(unit):
            self.spawned_pid = None
            return self._backend.start_unit(unit)
        request = self._profile.spawn_request()
        if request is None:
            return False
        self.spawned_pid = self._backend.spawn(request)
        return self.spawned_pid is not None

    def stop(self) -> bool:
        unit = self._profile.unit()
        if unit is not None and self._backend.unit_exists(unit):
            return self._backend.stop_unit(unit)
        return self._profile.unmanaged_stop_ok()

    def managed(self) -> bool:
        unit = self._profile.unit()
        return unit is not None and self._backend.unit_exists(unit)

    def installed(self) -> bool:
        return self._profile.installed()

    def restart(self) -> bool:
        ok = self.stop()
        if not ok:
            logger.warning("stop_service returned False during restart — attempting start anyway")
        return self.start()
