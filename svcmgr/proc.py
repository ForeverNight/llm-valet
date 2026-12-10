"""Detached spawn shared by every backend.

The backend chooses the detach style. A Linux profile exercised on a Windows
developer machine must still use the POSIX flags.
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Literal

from svcmgr.base import SpawnRequest

logger = logging.getLogger(__name__)

Detach = Literal["posix", "windows"]

# DETACHED_PROCESS | CREATE_NO_WINDOW. The child survives the parent console.
_WINDOWS_DETACH = 0x00000008 | 0x08000000


def spawn_detached(request: SpawnRequest, *, detach: Detach) -> int | None:
    """Spawn argv. Do not log argv or env_overlay: paths and API keys travel there."""
    if not request.argv:
        logger.error("spawn rejected — empty argv")
        return False
    env = os.environ.copy()
    env.update(request.env_overlay)
    argv = list(request.argv)
    try:
        if detach == "windows":
            child = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                env=env,
                creationflags=_WINDOWS_DETACH,
            )
        else:
            child = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                env=env,
                start_new_session=True,
            )
    except OSError as exc:
        logger.error("failed to spawn process", extra={"error": type(exc).__name__})
        return None
    logger.info("spawned detached process")
    pid = child.pid
    return pid if isinstance(pid, int) else None
