import ipaddress
import logging
import os
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from llm_valet.resources.base import ResourceThresholds

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("~/.llm-valet/config.yaml").expanduser()

# RFC1918 + loopback — the only address space a local provider can legitimately occupy.
# Prevents SSRF via ollama_url: attacker redirecting to cloud metadata or internal services (T6).
_SAFE_PROVIDER_NETS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
]


def _validate_provider_url(url: str) -> bool:
    """Return True only if url targets localhost or an RFC1918 address."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = parsed.hostname or ""
        if not host:
            return False
        if host in ("localhost", "::1"):
            return True
        if host.endswith(".local"):
            # .local mDNS — LAN Ollama on another machine; acceptable
            return True
        addr = ipaddress.ip_address(host)
        return any(addr in net for net in _SAFE_PROVIDER_NETS)
    except Exception:
        return False


@dataclass
class Settings:
    # Service
    host: str = "127.0.0.1"
    port: int = 8765
    # Provider
    provider: str = "ollama"
    ollama_url: str = "http://127.0.0.1:11434"
    # llama.cpp (llama-server router). Ignored unless provider is "llamacpp".
    llama_url: str = "http://127.0.0.1:9931"
    llama_server_bin: str | None = None
    llama_models_dir: str | None = None
    llama_api_key: str = ""
    llama_ctx_size: int | None = None
    llama_n_gpu_layers: int | None = None
    llama_memory_margin_mib: int = 1024
    llama_manage_service: bool = False
    model_name: str | None = None
    # Auth
    api_key: str = ""
    key_acknowledged: bool = False
    # CORS / trusted hosts
    cors_origins: list[str] = field(default_factory=list)
    extra_allowed_hosts: list[str] = field(default_factory=list)
    # Thresholds
    thresholds: ResourceThresholds = field(default_factory=ResourceThresholds)
    # Logging
    log_file: str = "~/.llm-valet/valet.log"

    def acknowledge_key(self) -> None:
        self.key_acknowledged = True
        _save_settings(self)

    def apply_network_config(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.key_acknowledged = True
        _save_settings(self)

    def update_thresholds(self, data: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial threshold update and persist to disk.

        Raises ValueError for out-of-range or logically invalid values so the
        API layer can return a 400 without writing corrupt state to disk.
        """
        _PCT_FIELDS = {"ram_pause_pct", "ram_resume_pct", "cpu_pause_pct", "gpu_vram_pause_pct"}
        allowed = {f.name for f in ResourceThresholds.__dataclass_fields__.values()}
        candidate = asdict(self.thresholds)
        for key, value in data.items():
            if key in allowed:
                if key in _PCT_FIELDS:
                    if not isinstance(value, int | float):
                        raise ValueError(f"{key} must be a number")
                    if not (0.0 < float(value) <= 100.0):
                        raise ValueError(f"{key} must be between 0 and 100, got {value}")
                if key == "check_interval_seconds":
                    if not isinstance(value, int) or value < 1:
                        raise ValueError(
                            f"check_interval_seconds must be an integer >= 1, got {value}"
                        )
                candidate[key] = value
            else:
                safe_key = str(key).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
                logger.warning("unknown threshold key ignored", extra={"key": safe_key})
        # Validate hysteresis invariant on the merged candidate
        if float(candidate["ram_resume_pct"]) >= float(candidate["ram_pause_pct"]):
            raise ValueError(
                f"ram_resume_pct ({candidate['ram_resume_pct']}) must be less than "
                f"ram_pause_pct ({candidate['ram_pause_pct']})"
            )
        for key, value in candidate.items():
            if key in allowed:
                setattr(self.thresholds, key, value)
        _save_settings(self)
        return asdict(self.thresholds)


def load_settings() -> Settings:
    """Load settings from config.yaml, with env var overrides."""
    settings = Settings()

    if _CONFIG_PATH.is_file():
        _check_config_permissions(_CONFIG_PATH)
        try:
            with _CONFIG_PATH.open("r", encoding="utf-8") as f:
                raw: dict[str, Any] = yaml.safe_load(f) or {}
            _apply_yaml(settings, raw)
        except yaml.YAMLError as exc:
            logger.error(
                "config.yaml is corrupt and could not be parsed — "
                "delete %s to reset to defaults",
                _CONFIG_PATH,
                extra={"error": str(exc)},
            )

    _apply_env_overrides(settings)
    return settings


def _apply_yaml(settings: Settings, raw: dict[str, Any]) -> None:
    for key in (
        "host",
        "port",
        "provider",
        "model_name",
        "api_key",
        "key_acknowledged",
        "log_file",
    ):
        if key in raw:
            setattr(settings, key, raw[key])

    if "ollama_url" in raw:
        url = str(raw["ollama_url"])
        if _validate_provider_url(url):
            settings.ollama_url = url
        else:
            logger.warning(
                "ollama_url rejected — must be http(s) to localhost or RFC1918 address",
                extra={"url": url},
            )

    _apply_llama(settings, raw)

    if "cors_origins" in raw:
        settings.cors_origins = [str(x) for x in raw["cors_origins"]]
    if "extra_allowed_hosts" in raw:
        settings.extra_allowed_hosts = [str(x) for x in raw["extra_allowed_hosts"]]

    if "thresholds" in raw and isinstance(raw["thresholds"], dict):
        allowed = set(ResourceThresholds.__dataclass_fields__)
        _PCT_FIELDS = {"ram_pause_pct", "ram_resume_pct", "cpu_pause_pct", "gpu_vram_pause_pct"}
        candidate: dict[str, Any] = {}
        for key, value in raw["thresholds"].items():
            if key not in allowed:
                continue
            if key in _PCT_FIELDS:
                try:
                    v = float(value)
                except (TypeError, ValueError):
                    logger.warning(
                        "invalid threshold value ignored", extra={"key": key, "value": value}
                    )
                    continue
                if not (0.0 < v <= 100.0):
                    logger.warning(
                        "threshold out of range (0-100) ignored",
                        extra={"key": key, "value": value},
                    )
                    continue
            if key == "check_interval_seconds":
                if not isinstance(value, int) or value < 1:
                    logger.warning(
                        "check_interval_seconds must be an integer >= 1 — ignored",
                        extra={"value": value},
                    )
                    continue
            candidate[key] = value
        # Validate hysteresis invariant on the merged candidate before applying
        merged_pause = float(candidate.get("ram_pause_pct", settings.thresholds.ram_pause_pct))
        merged_resume = float(candidate.get("ram_resume_pct", settings.thresholds.ram_resume_pct))
        if merged_resume >= merged_pause:
            logger.warning(
                "config.yaml: ram_resume_pct >= ram_pause_pct — threshold block ignored",
                extra={"ram_resume_pct": merged_resume, "ram_pause_pct": merged_pause},
            )
        else:
            for key, value in candidate.items():
                setattr(settings.thresholds, key, value)


def _apply_llama(settings: Settings, raw: dict[str, Any]) -> None:
    """Apply llama.cpp keys. Invalid values are logged and left at the default."""
    if "llama_url" in raw:
        url = str(raw["llama_url"])
        if _validate_provider_url(url):
            settings.llama_url = url
        else:
            logger.warning(
                "llama_url rejected — must be http(s) to localhost or RFC1918 address",
                extra={"url": url},
            )

    if "llama_api_key" in raw and raw["llama_api_key"] is not None:
        settings.llama_api_key = str(raw["llama_api_key"])

    if "llama_server_bin" in raw and raw["llama_server_bin"] not in (None, ""):
        bin_path = Path(str(raw["llama_server_bin"])).expanduser()
        # Reject anything that is not a regular file. Do not log the path.
        if bin_path.is_file():
            settings.llama_server_bin = str(bin_path)
        else:
            logger.warning("llama_server_bin rejected — not an existing file")

    if "llama_models_dir" in raw and raw["llama_models_dir"] not in (None, ""):
        raw_dir = str(raw["llama_models_dir"])
        # ".." is rejected before resolve() so a traversal cannot land on a real directory.
        if ".." in Path(raw_dir).parts:
            logger.warning("llama_models_dir rejected — path must not contain '..'")
        else:
            models_dir = Path(raw_dir).expanduser()
            if models_dir.is_dir():
                settings.llama_models_dir = str(models_dir.resolve())
            else:
                logger.warning("llama_models_dir rejected — not an existing directory")

    _take_optional_int(settings, raw, "llama_ctx_size", minimum=512)
    _take_optional_int(settings, raw, "llama_n_gpu_layers", minimum=0)

    if "llama_memory_margin_mib" in raw:
        margin = raw["llama_memory_margin_mib"]
        if isinstance(margin, bool) or not isinstance(margin, int) or margin < 0:
            logger.warning("llama_memory_margin_mib rejected — must be an integer >= 0")
        else:
            settings.llama_memory_margin_mib = margin

    if "llama_manage_service" in raw:
        flag = raw["llama_manage_service"]
        if isinstance(flag, bool):
            settings.llama_manage_service = flag
        else:
            logger.warning("llama_manage_service rejected — must be a boolean")


def _take_optional_int(settings: Settings, raw: dict[str, Any], key: str, *, minimum: int) -> None:
    """Set an optional int field. None clears it. Invalid values keep the default."""
    if key not in raw:
        return
    value = raw[key]
    parsed: int | None
    if value is None:
        parsed = None
    elif isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        logger.warning("%s rejected — must be an integer >= %d or null", key, minimum)
        return
    else:
        parsed = value
    if key == "llama_ctx_size":
        settings.llama_ctx_size = parsed
    elif key == "llama_n_gpu_layers":
        settings.llama_n_gpu_layers = parsed


def _apply_env_overrides(settings: Settings) -> None:
    if val := os.environ.get("LLM_VALET_HOST"):
        settings.host = val
    if val := os.environ.get("LLM_VALET_PORT"):
        try:
            settings.port = int(val)
        except ValueError:
            logger.warning(
                "LLM_VALET_PORT is not a valid integer — using default %d",
                settings.port,
                extra={"value": val},
            )
    if val := os.environ.get("LLM_VALET_API_KEY"):
        settings.api_key = val
    if val := os.environ.get("LLM_VALET_PROVIDER"):
        settings.provider = val


def _save_settings(settings: Settings) -> None:
    """Persist settings to config.yaml with 0600 permissions."""
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    raw = {
        "host": settings.host,
        "port": settings.port,
        "provider": settings.provider,
        "ollama_url": settings.ollama_url,
        "llama_url": settings.llama_url,
        "llama_server_bin": settings.llama_server_bin,
        "llama_models_dir": settings.llama_models_dir,
        "llama_api_key": settings.llama_api_key,
        "llama_ctx_size": settings.llama_ctx_size,
        "llama_n_gpu_layers": settings.llama_n_gpu_layers,
        "llama_memory_margin_mib": settings.llama_memory_margin_mib,
        "llama_manage_service": settings.llama_manage_service,
        "model_name": settings.model_name,
        "api_key": settings.api_key,
        "key_acknowledged": settings.key_acknowledged,
        "cors_origins": settings.cors_origins,
        "extra_allowed_hosts": settings.extra_allowed_hosts,
        "log_file": settings.log_file,
        "thresholds": asdict(settings.thresholds),
    }
    with _CONFIG_PATH.open("w", encoding="utf-8") as f:
        yaml.safe_dump(raw, f, default_flow_style=False)

    # Enforce 0600 — api_key must not be world-readable (T8).
    # On Windows, Python's chmod only controls the read-only attribute and does not
    # set ACLs — this mitigation is macOS/Linux only. Full Windows enforcement
    # requires icacls and is deferred to v1.x.
    try:
        _CONFIG_PATH.chmod(0o600)
    except OSError:
        logger.warning(
            "could not set config.yaml to 0600 — " "delete %s and restart to reset permissions",
            _CONFIG_PATH,
        )


def _check_config_permissions(path: Path) -> None:
    """Warn on startup if config.yaml is world-readable."""
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            logger.warning(
                "config.yaml is readable by group/other — consider chmod 0600",
                extra={"path": str(path)},
            )
    except OSError:
        logger.debug("could not stat config.yaml — delete %s to reset", _CONFIG_PATH)
