"""Linux service backend: systemd --user and detached spawn.

llm-valet never calls systemctl without --user and never uses sudo. A root-owned
system unit is invisible here; the profile then falls back to a user process.
"""

from __future__ import annotations

import logging
import re
import subprocess

from svcmgr.base import SpawnRequest, SystemdUserUnit, Unit

logger = logging.getLogger(__name__)

_UNIT_RE = re.compile(r"^[a-zA-Z0-9:._@-]+$")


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
    if not isinstance(unit, SystemdUserUnit) or _UNIT_RE.fullmatch(unit.name) is None:
        return False
    return _systemctl(unit.name, "cat")


def start_unit(unit: Unit) -> bool:
    if not isinstance(unit, SystemdUserUnit):
        logger.error("unsupported unit for linux")
        return False
    return _systemctl(unit.name, "start")


def stop_unit(unit: Unit) -> bool:
    if not isinstance(unit, SystemdUserUnit):
        logger.error("unsupported unit for linux")
        return False
    return _systemctl(unit.name, "stop")


def daemon_reload() -> bool:
    """Reload user units after a profile writes one. Never a system reload."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.error(
            "systemctl error",
            extra={"action": "daemon-reload", "error": type(exc).__name__},
        )
        return False
    if result.returncode == 0:
        logger.info("systemctl --user succeeded", extra={"action": "daemon-reload"})
        return True
    logger.error(
        "systemctl --user failed",
        extra={"action": "daemon-reload", "stderr": result.stderr.strip()},
    )
    return False


def spawn(request: SpawnRequest) -> int | None:
    from svcmgr.proc import spawn_detached

    return spawn_detached(request, detach="posix")


def _systemctl(name: str, action: str) -> bool:
    if _UNIT_RE.fullmatch(name) is None or action not in {"cat", "start", "stop"}:
        logger.error("systemctl arguments rejected", extra={"action": action})
        return False
    try:
        result = subprocess.run(
            ["systemctl", "--user", action, name],
            capture_output=True,
            text=True,
            timeout=5 if action == "cat" else 30,
            shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.error("systemctl error", extra={"action": action, "error": type(exc).__name__})
        return False
    if action == "cat":
        return result.returncode == 0
    if result.returncode == 0:
        logger.info("systemctl --user succeeded", extra={"action": action})
        return True
    if action == "stop" and "not loaded" in result.stderr:
        logger.info("systemctl --user stop — unit was not running")
        return True
    logger.error(
        "systemctl --user failed",
        extra={"action": action, "stderr": result.stderr.strip()},
    )
    return False


def start_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("linux").start()


def stop_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("linux").stop()


def restart_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("linux").restart()


def is_installed() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("linux").installed()
