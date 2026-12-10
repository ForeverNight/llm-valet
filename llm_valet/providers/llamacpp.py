"""llama-server router provider.

Pause unloads every loaded model and leaves the router process up.
Single-model servers (started with -m) are detected and refused: stopping
the process would collapse pause and stop, which this codebase keeps apart.

A proxied GET such as /props?model= autoloads a model when the router was
started with the default --models-autoload. Status and catalog reads stay
on the unproxied /props and /models routes.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import psutil

from llm_valet.providers.base import LLMProvider, ModelInfo, ProviderStatus
from svcmgr.base import ServiceController
from svcmgr.profiles import controller_for
from svcmgr.profiles.llamacpp import LlamaCppProfile, is_server

logger = logging.getLogger(__name__)

# Catalog ids are Hugging Face repo:quant strings, not filesystem paths.
_LLAMA_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/+-]{1,256}$")

_OCCUPIES = frozenset({"loaded", "loading", "sleeping"})
_RESIDENT = frozenset({"loaded", "loading"})

_START_ATTEMPTS = 30
_START_INTERVAL_S = 2.0
_STOP_POLLS = 30
_STOP_INTERVAL_S = 1.0


class LlamaCppProvider(LLMProvider):
    """Control a llama-server process that is running in router mode."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:9931",
        model_name: str | None = None,
        api_key: str = "",
        server_bin: str | None = None,
        models_dir: str | None = None,
        ctx_size: int | None = None,
        n_gpu_layers: int | None = None,
        memory_margin_mib: int = 1024,
        request_timeout: float = 15.0,
        unload_timeout: float = 30.0,
        load_timeout: float = 180.0,
        pull_timeout: float = 1800.0,
        poll_interval: float = 0.5,
        pull_poll_interval: float = 2.0,
        manage_service: bool = False,
        service: ServiceController | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model_name = model_name
        self._api_key = api_key
        self._server_bin = server_bin
        self._models_dir = models_dir
        self._ctx_size = ctx_size
        self._n_gpu_layers = n_gpu_layers
        self._memory_margin = memory_margin_mib
        self._timeout = request_timeout
        self._unload_timeout = unload_timeout
        self._load_timeout = load_timeout
        self._pull_timeout = pull_timeout
        self._poll_interval = poll_interval
        self._pull_poll_interval = pull_poll_interval
        self._last_model: str | None = None
        self._spawned_pid: int | None = None
        self._autoload = False
        self._auth_warned = False
        self._auth_hit = False
        self._load_lock = asyncio.Lock()
        self._profile = LlamaCppProfile(
            base_url=self._base_url,
            api_key=self._api_key,
            server_bin=self._server_bin,
            models_dir=self._models_dir,
            ctx_size=self._ctx_size,
            n_gpu_layers=self._n_gpu_layers,
            memory_margin_mib=self._memory_margin,
            manage_service=manage_service,
        )
        self._service = service if service is not None else controller_for(self._profile)

    @asynccontextmanager
    async def _controlling(self) -> AsyncIterator[None]:
        """Group one operation so a bad API key is logged once per streak.

        /health is public and returns 200 with a wrong key, so it must not
        clear the streak. A later authenticated 200 does.
        """
        self._auth_hit = False
        try:
            yield
        finally:
            if not self._auth_hit:
                self._auth_warned = False
            self._auth_hit = False

    def validate_model_name(self, name: str) -> bool:
        if not isinstance(name, str) or _LLAMA_MODEL_RE.fullmatch(name) is None:
            return False
        # The id is sent to the router as a catalog key, never opened as a path.
        # Still reject traversal so a future subprocess use cannot inherit it.
        if name.startswith("/") or ".." in name or "//" in name:
            return False
        return True

    async def health_check(self) -> bool:
        """GET /health. This is public and does not mean a model is loaded."""
        result = await self._request("GET", "/health", timeout=5.0)
        return result is not None and result.status_code == 200

    async def status(self) -> ProviderStatus:
        async with self._controlling():
            return await self._status()

    async def _status(self) -> ProviderStatus:
        if not await self.health_check():
            return ProviderStatus(
                running=False,
                model_loaded=False,
                model_name=None,
                memory_used_mb=None,
            )

        props = await self._props()
        role = _role_of(props)
        autoload = _autoload_of(props) if role == "router" else None
        self._autoload = autoload is True

        models = await self._catalog() if role == "router" else None
        if role != "router":
            return ProviderStatus(
                running=True,
                model_loaded=False,
                model_name=None,
                memory_used_mb=None,
                server_role=role,
                models_autoload=None,
                memory_supported=None,
            )

        resident = [m for m in (models or []) if _status_value(m) in _RESIDENT]
        model_name = _pick_name(resident, self._model_name)
        total_mb, vram_mb, n_ctx = _sum_memory(resident, model_name)
        return ProviderStatus(
            running=True,
            model_loaded=bool(resident),
            model_name=model_name,
            memory_used_mb=total_mb,
            size_vram_mb=vram_mb,
            loaded_context_length=n_ctx,
            server_role="router",
            models_autoload=autoload,
            memory_supported=_memory_supported(models),
        )

    async def list_models(self) -> list[ModelInfo]:
        async with self._controlling():
            return await self._list_models()

    async def _list_models(self) -> list[ModelInfo]:
        if not await self._ensure_router():
            return []
        models = await self._catalog()
        if models is None:
            return []
        listed: list[ModelInfo] = []
        for model in models:
            name = _model_id(model)
            if not name:
                continue
            ctx_raw = model.get("context_length")
            ctx = ctx_raw if isinstance(ctx_raw, int) and not isinstance(ctx_raw, bool) else None
            # This llama-server build does not report file size on GET /models.
            listed.append(ModelInfo(name=name, size_mb=0, context_length=ctx))
        return listed

    async def pause(self) -> bool:
        async with self._controlling():
            return await self._pause()

    async def _pause(self) -> bool:
        if not await self._ensure_router():
            return False
        models = await self._catalog()
        if models is None:
            return False
        targets = [m for m in models if _status_value(m) in _OCCUPIES]
        if not targets:
            return True
        if self._autoload:
            # No API turns autoload off. Unload anyway so RAM drops until the next request.
            logger.warning(
                "llama-server models_autoload is enabled — pause will not stick "
                "until the router is started with --no-models-autoload"
            )
        self._remember(targets)
        for model in targets:
            name = _model_id(model)
            if name and not await self._unload_one(name):
                return False
        return await self._wait_until(self._unload_timeout, _none_running)

    async def resume(self) -> bool:
        async with self._controlling():
            return await self._resume()

    async def _resume(self) -> bool:
        if not await self._ensure_router():
            return False
        models = await self._catalog()
        if models is None:
            return False
        name = self._resolve_name(models)
        if name is None:
            logger.warning("resume skipped — no model name available")
            return False
        return await self._load_and_wait(name)

    async def load_model(self, model_name: str, num_ctx: int | None = None) -> bool:
        async with self._controlling():
            async with self._load_lock:
                return await self._load_model_locked(model_name, num_ctx)

    async def _load_model_locked(self, model_name: str, num_ctx: int | None) -> bool:
        if not self.validate_model_name(model_name):
            logger.error("load_model rejected — invalid model name", extra={"model": model_name})
            return False
        if num_ctx is not None:
            # POST /models/load accepts only {"model"}. Context is a router startup flag.
            logger.warning(
                "num_ctx is ignored — llama-server context is fixed at router start",
                extra={"num_ctx": num_ctx},
            )
        if not await self._ensure_router():
            return False
        models = await self._catalog()
        if models is None:
            return False
        for model in models:
            current = _model_id(model)
            if current and current != model_name and _status_value(model) in _OCCUPIES:
                if not await self._unload_one(current):
                    return False
        if not await self._load_and_wait(model_name):
            return False
        self._model_name = model_name
        self._last_model = model_name
        return True

    async def delete_model(self, model_name: str) -> bool:
        async with self._controlling():
            return await self._delete_model(model_name)

    async def _delete_model(self, model_name: str) -> bool:
        if not self.validate_model_name(model_name):
            logger.error("delete_model rejected — invalid model name", extra={"model": model_name})
            return False
        if not await self._ensure_router():
            return False
        models = await self._catalog()
        if models is None:
            return False
        match = next((m for m in models if _model_id(m) == model_name), None)
        # Preset and --models-dir entries are not deletable. Do not unlink files here.
        if match is None or match.get("can_remove") is not True:
            logger.error("model is not in the llama.cpp cache", extra={"model": model_name})
            return False
        result = await self._request("DELETE", "/models", params={"model": model_name})
        if result is None or result.auth_failed:
            return False
        return _is_success(result)

    async def pull_model(self, model_name: str) -> bool:
        async with self._controlling():
            return await self._pull_model(model_name)

    async def _pull_model(self, model_name: str) -> bool:
        if not self.validate_model_name(model_name):
            logger.error("pull_model rejected — invalid model name", extra={"model": model_name})
            return False
        if not await self._ensure_router():
            return False
        result = await self._request(
            "POST",
            "/models",
            json_body={"model": model_name},
            timeout=30.0,
        )
        if result is None or result.auth_failed or not _is_success(result):
            return False
        return await self._wait_pulled(model_name)

    async def force_pause(self) -> bool:
        # Children hold the weights. The router process must stay up.
        if self._loopback():
            self._kill_children()
        return await self.pause()

    async def start(self) -> bool:
        if not self._loopback():
            logger.error("llama-server is remote — start it on that machine")
            return False
        if await self.health_check():
            logger.info("start called but llama-server is already running")
            return True
        if not self._service.start():
            return False
        self._spawned_pid = self._service.spawned_pid
        for _ in range(_START_ATTEMPTS):
            await asyncio.sleep(_START_INTERVAL_S)
            if await self.health_check():
                logger.info("llama-server is up")
                return True
        logger.error("llama-server did not come up within timeout")
        return False

    async def stop(self) -> bool:
        if not self._loopback():
            logger.error("llama-server is remote — stop it on that machine")
            return False
        await self.pause()
        # False means no unit owns the process, so a signal cannot fight KeepAlive.
        if not self._service.stop():
            proc = self._find_router()
            if proc is not None:
                _signal(proc, kill=False)
        for _ in range(_STOP_POLLS):
            if not await self.health_check():
                self._spawned_pid = None
                return True
            await asyncio.sleep(_STOP_INTERVAL_S)
        proc = self._find_router()
        if proc is not None:
            _signal(proc, kill=True)
            await asyncio.sleep(_STOP_INTERVAL_S)
        if not await self.health_check():
            self._spawned_pid = None
            return True
        return False

    # ── HTTP ────────────────────────────────────────────────────────────────

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            return {}
        return {"Authorization": f"Bearer {self._api_key}"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, object] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> "_Call | None":
        try:
            timeout_s = self._timeout if timeout is None else timeout
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.request(
                    method,
                    f"{self._base_url}{path}",
                    headers=self._headers(),
                    json=json_body,
                    params=params,
                )
        except httpx.HTTPError as exc:
            logger.error("llama-server request failed", extra={"error": str(exc), "path": path})
            return None

        auth_failed = resp.status_code == 401
        # /health stays public, so a 200 there must not end or hide a 401 streak.
        if path != "/health" and auth_failed:
            self._auth_hit = True
            if not self._auth_warned:
                logger.error("llama-server API key rejected")
                self._auth_warned = True

        data: object
        try:
            data = resp.json()
        except ValueError:
            data = None
        return _Call(status_code=resp.status_code, data=data, auth_failed=auth_failed)

    async def _props(self) -> dict[str, Any] | None:
        result = await self._request("GET", "/props")
        if result is None or result.auth_failed or result.status_code != 200:
            return None
        if not isinstance(result.data, dict):
            return None
        return result.data

    async def _catalog(self) -> list[dict[str, Any]] | None:
        result = await self._request("GET", "/models")
        if result is None or result.auth_failed or result.status_code != 200:
            return None
        if not isinstance(result.data, dict):
            return None
        raw = result.data.get("data")
        if not isinstance(raw, list):
            return None
        return [item for item in raw if isinstance(item, dict)]

    async def _ensure_router(self) -> bool:
        props = await self._props()
        if props is None:
            return False
        if props.get("role") != "router":
            logger.error("llama-server is not in router mode")
            return False
        self._autoload = props.get("models_autoload") is True
        return True

    async def _unload_one(self, name: str) -> bool:
        result = await self._request("POST", "/models/unload", json_body={"model": name})
        if result is None or result.auth_failed:
            return False
        if _is_success(result):
            return True
        # Already gone is the state pause wanted.
        return "not running" in _error_message(result).lower()

    async def _load_and_wait(self, name: str) -> bool:
        result = await self._request(
            "POST",
            "/models/load",
            json_body={"model": name},
            timeout=30.0,
        )
        if result is None or result.auth_failed:
            return False
        if not _is_success(result) and "already running" not in _error_message(result).lower():
            return False
        return await self._wait_loaded(name)

    async def _wait_loaded(self, name: str) -> bool:
        deadline = time.monotonic() + self._load_timeout
        while True:
            models = await self._catalog()
            if models is None:
                return False
            match = next((m for m in models if _model_id(m) == name), None)
            if match is not None:
                if _is_failed(match):
                    logger.error("llama-server model failed to load", extra={"model": name})
                    return False
                if _status_value(match) == "loaded":
                    return True
            if time.monotonic() >= deadline:
                logger.error("llama-server model did not finish loading", extra={"model": name})
                return False
            await asyncio.sleep(self._poll_interval)

    async def _wait_until(
        self,
        timeout: float,
        ready: Callable[[list[dict[str, Any]]], bool],
    ) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            models = await self._catalog()
            if models is None:
                return False
            if ready(models):
                return True
            if time.monotonic() >= deadline:
                logger.error("llama-server did not reach the expected state before timeout")
                return False
            await asyncio.sleep(self._poll_interval)

    async def _wait_pulled(self, name: str) -> bool:
        deadline = time.monotonic() + self._pull_timeout
        while True:
            models = await self._catalog()
            if models is None:
                return False
            match = next((m for m in models if _model_id(m) == name), None)
            if match is not None and _status_value(match) != "downloading":
                if _status_value(match) == "incomplete" or _is_failed(match):
                    return False
                return True
            if time.monotonic() >= deadline:
                logger.error("llama-server model download did not finish", extra={"model": name})
                return False
            await asyncio.sleep(self._pull_poll_interval)

    def _resolve_name(self, models: list[dict[str, Any]]) -> str | None:
        if self._model_name:
            if not self.validate_model_name(self._model_name):
                logger.error("configured model name failed validation")
                return None
            return self._model_name
        if self._last_model and self.validate_model_name(self._last_model):
            return self._last_model
        ids = [mid for model in models if (mid := _model_id(model))]
        if len(ids) == 1:
            return ids[0]
        return None

    def _remember(self, targets: list[dict[str, Any]]) -> None:
        ids = [_model_id(model) for model in targets]
        ids = [mid for mid in ids if mid]
        if not ids:
            return
        if self._model_name and self._model_name in ids:
            self._last_model = self._model_name
        else:
            self._last_model = ids[0]

    # ── Process ─────────────────────────────────────────────────────────────

    def _loopback(self) -> bool:
        return self._profile.loopback()

    def _find_router(self) -> psutil.Process | None:
        return self._profile.find_router(self._spawned_pid)

    def _kill_children(self) -> None:
        router = self._find_router()
        if router is None:
            return
        try:
            children = router.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return
        for child in children:
            if child.pid == router.pid:
                continue
            _signal(child, kill=True)


class _Call:
    def __init__(self, status_code: int, data: object, auth_failed: bool) -> None:
        self.status_code = status_code
        self.data = data
        self.auth_failed = auth_failed


def _role_of(props: dict[str, Any] | None) -> str | None:
    if props is None:
        return None
    if props.get("role") == "router":
        return "router"
    return "instance"


def _autoload_of(props: dict[str, Any] | None) -> bool | None:
    if props is None or "models_autoload" not in props:
        return None
    value = props.get("models_autoload")
    if isinstance(value, bool):
        return value
    return None


def _model_id(model: dict[str, Any]) -> str:
    raw = model.get("id")
    return raw if isinstance(raw, str) else ""


def _status_value(model: dict[str, Any]) -> str:
    status = model.get("status")
    if not isinstance(status, dict):
        return ""
    value = status.get("value")
    return value if isinstance(value, str) else ""


def _is_failed(model: dict[str, Any]) -> bool:
    status = model.get("status")
    return isinstance(status, dict) and status.get("failed") is True


def _is_success(result: _Call) -> bool:
    return (
        result.status_code == 200
        and isinstance(result.data, dict)
        and result.data.get("success") is True
    )


def _error_message(result: _Call) -> str:
    if not isinstance(result.data, dict):
        return ""
    err = result.data.get("error")
    if not isinstance(err, dict):
        return ""
    message = err.get("message")
    return message if isinstance(message, str) else ""


def _none_running(models: list[dict[str, Any]]) -> bool:
    return all(_status_value(model) not in _OCCUPIES for model in models)


def _pick_name(resident: list[dict[str, Any]], configured: str | None) -> str | None:
    if configured:
        for model in resident:
            if _model_id(model) == configured:
                return configured
    if not resident:
        return None
    name = _model_id(resident[0])
    return name or None


def _memory_supported(models: list[dict[str, Any]] | None) -> bool | None:
    if not models:
        return None
    return any(isinstance(model.get("memory"), dict) for model in models)


def _device_bytes(device: dict[str, Any]) -> int:
    total = 0
    for key in ("model", "context", "compute"):
        value = device.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            total += value
    return total


def _effective_bytes(model: dict[str, Any]) -> tuple[int, int, int | None] | None:
    memory = model.get("memory")
    if not isinstance(memory, dict):
        return None
    effective = memory.get("effective")
    if not isinstance(effective, dict):
        return None
    devices = effective.get("devices")
    if not isinstance(devices, list):
        return None
    total = 0
    vram = 0
    saw = False
    for device in devices:
        if not isinstance(device, dict):
            continue
        saw = True
        used = _device_bytes(device)
        total += used
        if device.get("kind") == "device":
            vram += used
    if not saw:
        return None
    n_ctx = effective.get("n_ctx")
    ctx = n_ctx if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) else None
    return total, vram, ctx


def _sum_memory(
    resident: list[dict[str, Any]], prefer: str | None
) -> tuple[int | None, int | None, int | None]:
    total = 0
    vram = 0
    ctx: int | None = None
    saw = False
    for model in resident:
        measured = _effective_bytes(model)
        if measured is None:
            continue
        saw = True
        total += measured[0]
        vram += measured[1]
        if prefer and _model_id(model) == prefer and measured[2] is not None:
            ctx = measured[2]
        elif ctx is None:
            ctx = measured[2]
    if not saw:
        return None, None, None
    return total // (1024 * 1024), vram // (1024 * 1024), ctx


def _signal(proc: psutil.Process, *, kill: bool) -> bool:
    """Signal only after the name still matches, so a reused pid is left alone."""
    try:
        if not is_server(proc):
            return False
        if kill:
            proc.kill()
        else:
            proc.terminate()
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
