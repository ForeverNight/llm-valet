"""macOS service backend: launchd user agents and menu-bar apps.

Product names, plists, and binaries live in a profile. This module only
runs launchctl in the gui/<uid> domain and open/osascript for an app bundle.
"""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

from svcmgr.base import AppUnit, LaunchdUnit, SpawnRequest, Unit

logger = logging.getLogger(__name__)

# Quotes and path separators cannot reach osascript or `open -a`.
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,64}$")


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
    if isinstance(unit, AppUnit):
        bundle = _app_bundle(unit.exe)
        return bundle is not None and bundle.is_dir()
    if isinstance(unit, LaunchdUnit):
        return unit.plist.is_file()
    return False


def start_unit(unit: Unit) -> bool:
    if isinstance(unit, AppUnit):
        return _open_app(unit.app_name)
    if isinstance(unit, LaunchdUnit):
        return _launchctl("bootstrap", unit.label, plist=unit.plist)
    logger.error("unsupported unit for macos")
    return False


def stop_unit(unit: Unit) -> bool:
    if isinstance(unit, AppUnit):
        if _quit_app(unit.app_name):
            return True
        return _terminate_exe(unit.exe)
    if isinstance(unit, LaunchdUnit):
        return _launchctl("bootout", unit.label)
    logger.error("unsupported unit for macos")
    return False


def spawn(request: SpawnRequest) -> int | None:
    from svcmgr.proc import spawn_detached

    return spawn_detached(request, detach="posix")


def _app_bundle(exe: Path) -> Path | None:
    # AppUnit.exe is Bundle.app/Contents/MacOS/<name>. parents[2] is the bundle.
    if len(exe.parents) < 3:
        return None
    bundle = exe.parents[2]
    if bundle.suffix != ".app":
        return None
    return bundle


def _open_app(app_name: str) -> bool:
    if _APP_NAME_RE.fullmatch(app_name) is None:
        logger.error("app name rejected")
        return False
    try:
        result = subprocess.run(
            ["open", "-a", app_name],
            capture_output=True,
            text=True,
            timeout=15,
            shell=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.error("open app failed", extra={"error": type(exc).__name__})
        return False
    if result.returncode == 0:
        logger.info("app launched", extra={"app": app_name})
        return True
    logger.error("open app failed", extra={"stderr": result.stderr.strip()})
    return False


def _quit_app(app_name: str) -> bool:
    if _APP_NAME_RE.fullmatch(app_name) is None:
        logger.error("app name rejected")
        return False
    try:
        result = subprocess.run(
            ["osascript", "-e", f'quit app "{app_name}"'],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("osascript unavailable", extra={"error": type(exc).__name__})
        return False
    if result.returncode == 0:
        logger.info("app quit via osascript", extra={"app": app_name})
        return True
    logger.warning(
        "osascript quit failed — falling back to process termination",
        extra={"stderr": result.stderr.strip()},
    )
    return False


def _terminate_exe(exe: Path) -> bool:
    """SIGTERM the process whose exe path is exactly this bundle executable."""
    import psutil

    target = str(exe).lower()
    for proc in psutil.process_iter(["exe"]):
        try:
            found = (proc.info.get("exe") or "").lower()
            if found == target:
                proc.terminate()
                logger.info("app process terminated", extra={"pid": proc.pid})
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    logger.warning("app process not found for termination")
    return False


def _launchctl(action: str, label: str, plist: Path | None = None) -> bool:
    """bootstrap or bootout a user agent. The domain is gui/<uid>, never system."""
    import os

    uid = os.getuid()  # type: ignore[attr-defined]  # not in Windows stubs; file is macOS-only
    domain = f"gui/{uid}"

    if action == "bootstrap":
        if plist is None or not plist.is_file():
            logger.error("launchctl bootstrap: plist not found", extra={"label": label})
            return False
        cmd = ["launchctl", "bootstrap", domain, str(plist)]
    elif action == "bootout":
        cmd = ["launchctl", "bootout", f"{domain}/{label}"]
    else:
        logger.error("unknown launchctl action", extra={"action": action})
        return False

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15, shell=False)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.error("launchctl error", extra={"action": action, "error": type(exc).__name__})
        return False

    if result.returncode == 0:
        logger.info("launchctl succeeded", extra={"action": action, "label": label})
        return True
    if action == "bootout" and "No such process" in result.stderr:
        logger.info("launchctl bootout — service was not running", extra={"label": label})
        return True
    logger.error(
        "launchctl failed",
        extra={"action": action, "label": label, "stderr": result.stderr.strip()},
    )
    return False


def start_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("darwin").start()


def stop_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("darwin").stop()


def restart_service() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("darwin").restart()


def is_installed() -> bool:
    from svcmgr.profiles import legacy_controller

    return legacy_controller("darwin").installed()
