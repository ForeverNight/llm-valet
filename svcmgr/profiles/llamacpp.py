"""llama-server router service identity.

The process is a router: argv never includes -m, --hf, or --model.
The API key is LLAMA_API_KEY in the environment, never an argument.
"""

from __future__ import annotations

import logging
import os
import plistlib
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import psutil

from svcmgr.base import LaunchdUnit, SpawnRequest, SystemdUserUnit, Unit

logger = logging.getLogger(__name__)

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_SERVER_NAMES = frozenset({"llama-server", "llama-server.exe"})
_KEY_RE = re.compile(r"^[A-Za-z0-9._~+/-]{1,256}$")
_PLAIN_ARG_RE = re.compile(r"^[A-Za-z0-9_./:\\@+-]+$")

LAUNCHD_LABEL = "com.legionforge.llm-valet.llama-server"
SYSTEMD_UNIT = "llm-valet-llama-server.service"


class LlamaCppProfile:
    """Spawn and identify a loopback llama-server. Unit install arrives separately."""

    name = "llamacpp"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        server_bin: str | None = None,
        models_dir: str | None = None,
        ctx_size: int | None = None,
        n_gpu_layers: int | None = None,
        memory_margin_mib: int = 1024,
        manage_service: bool = False,
        unit_dir: Path | None = None,
        platform: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._server_bin = server_bin
        self._models_dir = models_dir
        self._ctx_size = ctx_size
        self._n_gpu_layers = n_gpu_layers
        self._memory_margin = memory_margin_mib
        self._manage = manage_service
        self._unit_dir = unit_dir
        self._platform = sys.platform if platform is None else platform
        self._abort = False
        self._logged_leftover = False

    def prepare_start(self) -> None:
        self._abort = False
        if not self.loopback():
            return
        path = self._unit_file()
        if not self._manage:
            if path is not None and path.is_file() and not self._logged_leftover:
                logger.warning(
                    "llama-server unit is installed and llama_manage_service is off — "
                    "settings changes will not apply until the flag is on"
                )
                self._logged_leftover = True
            return
        if self._platform == "win32":
            logger.error("llama-server user service install is not available on Windows")
            return
        if path is None or not self._write_unit(path):
            self._abort = True
            return
        if self._platform == "linux":
            from svcmgr.linux import daemon_reload

            if not daemon_reload():
                self._abort = True

    def unit(self) -> Unit | None:
        if self._abort or not self.loopback():
            return None
        path = self._unit_file()
        if path is None or not path.is_file():
            return None
        if self._platform == "darwin":
            return LaunchdUnit(LAUNCHD_LABEL, path)
        if self._platform == "linux":
            return SystemdUserUnit(SYSTEMD_UNIT)
        return None

    def spawn_request(self) -> SpawnRequest | None:
        if self._abort or not self.loopback():
            return None
        binary = self.resolve_bin(log=True)
        if binary is None:
            return None
        env: dict[str, str] = {}
        if self._api_key:
            env["LLAMA_API_KEY"] = self._api_key
        return SpawnRequest(argv=tuple(self.argv(binary)), env_overlay=env)

    def unmanaged_stop_ok(self) -> bool:
        return False

    def installed(self) -> bool:
        return self.resolve_bin(log=False) is not None

    def loopback(self) -> bool:
        host = (urlparse(self._base_url).hostname or "").lower()
        return host in _LOOPBACK

    def resolve_bin(self, *, log: bool = True) -> str | None:
        if self._server_bin:
            if Path(self._server_bin).is_file():
                return self._server_bin
            if log:
                logger.error("llama-server binary not found")
            return None
        found = shutil.which("llama-server")
        if not found:
            if log:
                logger.error("llama-server binary not found")
            return None
        return found

    def argv(self, binary: str) -> list[str]:
        parsed = urlparse(self._base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9931
        argv = [binary, "--host", host, "--port", str(port), "--no-models-autoload"]
        if self._memory_margin > 0:
            argv.extend(["--models-memory-margin", str(self._memory_margin)])
        if self._models_dir:
            argv.extend(["--models-dir", self._models_dir])
        if self._ctx_size is not None:
            argv.extend(["--ctx-size", str(self._ctx_size)])
        if self._n_gpu_layers is not None:
            argv.extend(["--n-gpu-layers", str(self._n_gpu_layers)])
        return argv

    def _unit_file(self) -> Path | None:
        if self._platform == "darwin":
            directory = self._unit_dir or Path("~/Library/LaunchAgents").expanduser()
            return directory / f"{LAUNCHD_LABEL}.plist"
        if self._platform == "linux":
            directory = self._unit_dir or Path("~/.config/systemd/user").expanduser()
            return directory / SYSTEMD_UNIT
        return None

    def _write_unit(self, path: Path) -> bool:
        binary = self.resolve_bin(log=True)
        if binary is None:
            return False
        argv = self.argv(binary)
        if any("\n" in arg or "\r" in arg for arg in argv):
            logger.error("llama-server unit rejected — path contains a newline")
            return False
        key = self._key_for_unit()
        if key is None:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._platform == "darwin":
            return _write_plist(path, argv, key)
        if self._platform == "linux":
            return _write_systemd(path, argv, key)
        return False

    def _key_for_unit(self) -> str | None:
        """Empty string omits the env entry. None refuses to write the unit."""
        if not self._api_key:
            return ""
        if _KEY_RE.fullmatch(self._api_key) is None:
            logger.error("llama_api_key rejected for service unit")
            return None
        return self._api_key

    def find_router(self, fallback_pid: int | None) -> psutil.Process | None:
        if not self.loopback():
            return None
        port = urlparse(self._base_url).port or 9931
        connections: list[Any] = []
        try:
            connections = list(psutil.net_connections(kind="inet"))
        except (psutil.AccessDenied, OSError) as exc:
            logger.warning("could not list listening sockets", extra={"error": type(exc).__name__})
        for conn in connections:
            if getattr(conn, "status", None) != psutil.CONN_LISTEN:
                continue
            laddr = getattr(conn, "laddr", None)
            if getattr(laddr, "port", None) != port:
                continue
            pid = getattr(conn, "pid", None)
            if not isinstance(pid, int):
                continue
            proc = _process(pid)
            if proc is not None and is_server(proc):
                return proc
        if fallback_pid is None:
            return None
        proc = _process(fallback_pid)
        if proc is not None and is_server(proc):
            return proc
        return None


def _write_plist(path: Path, argv: list[str], key: str) -> bool:
    payload: dict[str, object] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
    }
    if key:
        payload["EnvironmentVariables"] = {"LLAMA_API_KEY": key}
    with path.open("wb") as handle:
        plistlib.dump(payload, handle)
    _restrict(path)
    return True


def _write_systemd(path: Path, argv: list[str], key: str) -> bool:
    rendered: list[str] = []
    for arg in argv:
        piece = _systemd_arg(arg)
        if piece is None:
            logger.error("llama-server unit rejected — argument cannot be serialized")
            return False
        rendered.append(piece)
    lines = [
        "[Unit]",
        "Description=llm-valet llama-server",
        "",
        "[Service]",
        "ExecStart=" + " ".join(rendered),
    ]
    if key:
        lines.append(f"Environment=LLAMA_API_KEY={key}")
    lines.extend(
        [
            "Restart=on-failure",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")
    _restrict(path)
    return True


def _systemd_arg(arg: str) -> str | None:
    # % is a systemd specifier. Newlines would break the unit file.
    if "\n" in arg or "\r" in arg or "%" in arg:
        return None
    if _PLAIN_ARG_RE.fullmatch(arg):
        return arg
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _restrict(path: Path) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def is_server(proc: psutil.Process) -> bool:
    try:
        name = (proc.name() or "").lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return name in _SERVER_NAMES


def _process(pid: int) -> psutil.Process | None:
    try:
        return psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None
