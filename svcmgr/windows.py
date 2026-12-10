"""Windows service backend: sc.exe for an existing service, or a detached process.

sc create needs an elevated token. This module never creates a service.
"""

from __future__ import annotations

import logging
import re
import subprocess

from svcmgr.base import SpawnRequest, Unit, WindowsService

logger = logging.getLogger(__name__)

_SERVICE_RE = re.compile(r"^[A-Za-z0-9_ .-]{1,80}$")
_SC_ACTIONS = frozenset({"query", "start", "stop"})


class Backend:
    def unit_exists(self, unit: Unit) -> bool:
        return unit_exists(unit)

    def start_unit(self, unit: Unit) -> bool:
        return start_unit(unit)

    def stop_unit(self, unit: Unit) -> bool:
        return stop_unit(unit)

    def spawn(self, request: SpawnRequest) -> int | None:
        return spawn(request)


def unit_exists(unit: Unit) -> bool:
    if not isinstance(unit, WindowsService):
        return False
    return _sc(unit.name, "query")


def start_unit(unit: Unit) -> bool:
    if not isinstance(unit, WindowsService):
        logger.error("unsupported unit for windows")
        return False
    return _sc(unit.name, "start")


def stop_unit(unit: Unit) -> bool:
    if not isinstance(unit, WindowsService):
        logger.error("unsupported unit for windows")
        return False
    return _sc(unit.name, "stop")


def spawn(request: SpawnRequest) -> int | None:
    from svcmgr.proc import spawn_detached

    return spawn_detached(request, detach="windows")


def _sc(name: str, action: str) -> bool:
    if action not in _SC_ACTIONS or _SERVICE_RE.fullmatch(name) is None:
        logger.error("sc arguments rejected", extra={"action": action})
        return False
    try:
        result = subprocess.run(
            ["sc", action, name],
            capture_output=True,
            text=True,
            timeout=5 if action == "query" else 60,
            shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.error("sc.exe error", extra={"action": action, "error": type(exc).__name__})
        return False
    if action == "query":
        return result.returncode == 0
    if result.returncode == 0:
        logger.info("sc.exe succeeded", extra={"action": action})
        return True
    if action == "stop" and "1062" in result.stdout:
        logger.info("sc stop — service was already stopped")
        return True
    logger.error("sc.exe failed", extra={"action": action, "stdout": result.stdout.strip()})
    return False


def start_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("win32").start()


def stop_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("win32").stop()


def restart_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("win32").restart()


def is_installed() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("win32").installed()
