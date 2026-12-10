"""LlamaCppProvider HTTP tests. llama-server is never contacted."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import httpx
import pytest

from llm_valet.providers.llamacpp import LlamaCppProvider

_MIB = 1024 * 1024


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += float(seconds)


class _Resp:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Server:
    """Scripted llama-server. Mutate fields between polls to move a model along."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.health_status = 200
        self.props_status = 200
        self.models_status = 200
        self.props: dict[str, Any] = {"role": "router", "models_autoload": False}
        self.models: list[dict[str, Any]] = []
        self.action_status = 200
        self.action_body: dict[str, Any] = {"success": True}
        self.on_load = None
        self.on_unload = None
        self.on_pull = None
        self.on_delete = None
        self.error: Exception | None = None

    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        params: dict[str, str] | None = None,
    ) -> _Resp:
        path = urlparse(url).path
        self.calls.append(
            {
                "method": method,
                "path": path,
                "url": url,
                "headers": headers or {},
                "json": json,
                "params": params,
            }
        )
        if self.error is not None:
            raise self.error
        if path == "/health":
            return _Resp(self.health_status, {"status": "ok"})
        if path == "/props":
            return _Resp(self.props_status, self.props)
        if path == "/models" and method == "GET":
            return _Resp(self.models_status, {"data": self.models})
        if path == "/models/load" and self.on_load is not None:
            self.on_load(json or {})
        if path == "/models/unload" and self.on_unload is not None:
            self.on_unload(json or {})
        if path == "/models" and method == "POST" and self.on_pull is not None:
            self.on_pull(json or {})
        if path == "/models" and method == "DELETE" and self.on_delete is not None:
            self.on_delete(params or {})
        return _Resp(self.action_status, self.action_body)


def _install(monkeypatch: pytest.MonkeyPatch, server: _Server) -> None:
    def factory(*_args: object, **_kwargs: object) -> MagicMock:
        client = MagicMock()
        client.request = server.request
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        return client

    monkeypatch.setattr("llm_valet.providers.llamacpp.httpx.AsyncClient", factory)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    ticking = _Clock()
    monkeypatch.setattr("llm_valet.providers.llamacpp.time.monotonic", ticking.monotonic)
    monkeypatch.setattr("llm_valet.providers.llamacpp.asyncio.sleep", ticking.sleep)
    return ticking


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    scripted = _Server()
    _install(monkeypatch, scripted)
    return scripted


def _provider(**kwargs: object) -> LlamaCppProvider:
    return LlamaCppProvider(**kwargs)  # type: ignore[arg-type]


def _model(
    model_id: str,
    value: str = "unloaded",
    *,
    failed: bool = False,
    memory: dict[str, Any] | None = None,
    can_remove: bool | None = None,
    context_length: object = 8192,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": model_id,
        "status": {"value": value, "failed": failed},
        "context_length": context_length,
    }
    if memory is not None:
        item["memory"] = memory
    if can_remove is not None:
        item["can_remove"] = can_remove
    return item


def _memory(n_ctx: int, device_bytes: int, host_bytes: int = 0) -> dict[str, Any]:
    devices: list[dict[str, Any]] = [
        {"kind": "device", "model": device_bytes, "context": 0, "compute": 0}
    ]
    if host_bytes:
        devices.append({"kind": "host", "model": host_bytes, "context": 0, "compute": 0})
    return {"effective": {"n_ctx": n_ctx, "devices": devices}}


def _paths(server: _Server, method: str, path: str) -> list[dict[str, Any]]:
    return [call for call in server.calls if call["method"] == method and call["path"] == path]


# ── health and status ─────────────────────────────────────────────────────────


class TestReadPath:
    async def test_health_true_only_on_200(self, server: _Server) -> None:
        provider = _provider()
        assert await provider.health_check() is True
        server.health_status = 503
        assert await provider.health_check() is False

    async def test_health_false_on_connection_error(self, server: _Server) -> None:
        server.error = httpx.ConnectError("refused")
        assert await _provider().health_check() is False

    async def test_status_down_when_health_fails(self, server: _Server) -> None:
        server.health_status = 503
        status = await _provider().status()
        assert status.running is False
        assert status.model_loaded is False
        assert _paths(server, "GET", "/props") == []

    async def test_status_does_not_proxy_props_or_slots(self, server: _Server) -> None:
        await _provider().status()
        props = _paths(server, "GET", "/props")
        assert props
        assert all(call["params"] in (None, {}) for call in props)
        assert all("/slots" not in call["url"] for call in server.calls)
        assert all("model=" not in call["url"] for call in server.calls)

    async def test_router_with_memory_maps_mib_and_context(self, server: _Server) -> None:
        server.props["models_autoload"] = False
        server.models = [
            _model(
                "ggml-org/demo:Q4_K_M",
                "loaded",
                memory=_memory(4096, 124 * _MIB, 10 * _MIB),
            )
        ]
        status = await _provider(model_name="ggml-org/demo:Q4_K_M").status()
        assert status.running is True
        assert status.model_loaded is True
        assert status.model_name == "ggml-org/demo:Q4_K_M"
        assert status.memory_used_mb == 134
        assert status.size_vram_mb == 124
        assert status.loaded_context_length == 4096
        assert status.server_role == "router"
        assert status.models_autoload is False
        assert status.memory_supported is True

    async def test_missing_memory_stays_none_and_list_size_is_zero(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "loaded", context_length=2048)]
        status = await _provider().status()
        assert status.model_loaded is True
        assert status.memory_used_mb is None
        assert status.size_vram_mb is None
        assert status.loaded_context_length is None
        assert status.memory_supported is False
        listed = await _provider().list_models()
        assert listed[0].name == "demo:Q4"
        assert listed[0].size_mb == 0
        assert listed[0].context_length == 2048

    async def test_sleeping_is_not_model_loaded(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "sleeping", memory=_memory(4096, 8 * _MIB))]
        status = await _provider().status()
        assert status.model_loaded is False
        assert status.model_name is None
        assert status.memory_used_mb is None

    async def test_loading_counts_as_resident_and_prefers_configured_context(
        self, server: _Server
    ) -> None:
        server.models = [
            _model("other:Q4", "loaded", memory=_memory(2048, 8 * _MIB)),
            _model("wanted:Q4", "loading", memory=_memory(8192, 16 * _MIB)),
        ]
        status = await _provider(model_name="wanted:Q4").status()
        assert status.model_loaded is True
        assert status.model_name == "wanted:Q4"
        assert status.memory_used_mb == 24
        assert status.loaded_context_length == 8192

    async def test_instance_role_refuses_catalog(self, server: _Server) -> None:
        server.props = {"role": "model"}
        status = await _provider().status()
        assert status.running is True
        assert status.model_loaded is False
        assert status.server_role == "instance"
        assert _paths(server, "GET", "/models") == []
        assert await _provider().list_models() == []

    async def test_bad_json_does_not_raise(self, server: _Server) -> None:
        server.props = ValueError("not json")  # type: ignore[assignment]
        status = await _provider().status()
        assert status.running is True
        assert status.model_loaded is False

    async def test_bearer_header_sent_and_key_not_logged(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = _provider(api_key="router-secret")
        with caplog.at_level("DEBUG"):
            assert await provider.health_check() is True
        assert server.calls[0]["headers"]["Authorization"] == "Bearer router-secret"
        assert "router-secret" not in caplog.text

    async def test_empty_key_sends_no_authorization(self, server: _Server) -> None:
        await _provider().health_check()
        assert "Authorization" not in server.calls[0]["headers"]

    async def test_models_401_is_logged_once_and_is_not_an_empty_catalog(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.models_status = 401
        provider = _provider()
        with caplog.at_level("ERROR"):
            first = await provider.status()
            second = await provider.status()
            assert caplog.text.count("llama-server API key rejected") == 1
            assert await provider.pause() is False
        assert first.running is True
        assert second.running is True
        assert _paths(server, "POST", "/models/unload") == []

        server.models_status = 200
        server.models = []
        await provider.status()
        server.models_status = 401
        with caplog.at_level("ERROR"):
            await provider.status()
        assert caplog.text.count("llama-server API key rejected") == 2

    async def test_empty_catalog_pause_is_success_without_post(self, server: _Server) -> None:
        server.models = []
        assert await _provider().pause() is True
        assert _paths(server, "POST", "/models/unload") == []


# ── pause, resume, load ───────────────────────────────────────────────────────


class TestPauseResumeLoad:
    async def test_pause_unloads_loaded_and_sleeping_then_waits(self, server: _Server) -> None:
        server.models = [
            _model("one:Q4", "loaded"),
            _model("two:Q4", "sleeping"),
        ]
        seen: list[str] = []

        def _unload(body: dict[str, object]) -> None:
            seen.append(str(body["model"]))
            if len(seen) < 2:
                return
            for model in server.models:
                model["status"] = {"value": "unloaded"}

        server.on_unload = _unload
        assert await _provider().pause() is True
        assert seen == ["one:Q4", "two:Q4"]
        assert len(_paths(server, "POST", "/models/unload")) == 2

    async def test_autoload_still_unloads_and_warns(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.props["models_autoload"] = True
        server.models = [_model("demo:Q4", "loaded")]

        def _unload(_body: dict[str, object]) -> None:
            server.models[0]["status"] = {"value": "unloaded"}

        server.on_unload = _unload
        with caplog.at_level("WARNING"):
            assert await _provider().pause() is True
        assert "models_autoload" in caplog.text
        assert _paths(server, "POST", "/models/unload")

    async def test_not_running_unload_is_success(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "loaded")]
        server.action_body = {"success": False, "error": {"message": "model is not running"}}

        def _unload(_body: dict[str, object]) -> None:
            server.models[0]["status"] = {"value": "unloaded"}

        server.on_unload = _unload
        assert await _provider().pause() is True

    async def test_pause_times_out_while_a_model_stays_loaded(
        self, server: _Server, clock: _Clock
    ) -> None:
        server.models = [_model("demo:Q4", "loaded")]
        provider = _provider(unload_timeout=1, poll_interval=0.5)
        assert await provider.pause() is False
        assert clock.sleeps

    async def test_non_router_pause_does_not_post(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.props = {}
        with caplog.at_level("ERROR"):
            assert await _provider().pause() is False
        assert "not in router mode" in caplog.text
        assert _paths(server, "POST", "/models/unload") == []

    async def test_resume_uses_configured_name(self, server: _Server) -> None:
        server.models = [_model("other:Q4", "unloaded"), _model("wanted:Q4", "unloaded")]

        def _load(body: dict[str, object]) -> None:
            assert body == {"model": "wanted:Q4"}
            for model in server.models:
                if model["id"] == "wanted:Q4":
                    model["status"] = {"value": "loaded"}

        server.on_load = _load
        assert await _provider(model_name="wanted:Q4").resume() is True

    async def test_resume_remembers_the_model_pause_unloaded(self, server: _Server) -> None:
        server.models = [_model("only:Q4", "loaded")]
        provider = _provider()

        def _unload(_body: dict[str, object]) -> None:
            server.models[0]["status"] = {"value": "unloaded"}

        server.on_unload = _unload
        assert await provider.pause() is True

        def _load(body: dict[str, object]) -> None:
            assert body == {"model": "only:Q4"}
            server.models[0]["status"] = {"value": "loaded"}

        server.on_load = _load
        assert await provider.resume() is True

    async def test_resume_fails_when_several_models_and_no_name(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.models = [_model("a:Q4", "unloaded"), _model("b:Q4", "unloaded")]
        with caplog.at_level("WARNING"):
            assert await _provider().resume() is False
        assert "no model name" in caplog.text
        assert _paths(server, "POST", "/models/load") == []

    async def test_load_polls_through_loading(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "unloaded")]
        reads = {"n": 0}

        def _load(_body: dict[str, object]) -> None:
            server.models[0]["status"] = {"value": "loading"}

        original = server.request

        async def _request(*args: object, **kwargs: object) -> _Resp:
            resp = await original(*args, **kwargs)  # type: ignore[arg-type]
            if kwargs.get("json") is None and args and False:
                return resp
            return resp

        server.on_load = _load

        def _flip_after_load(body: dict[str, object]) -> None:
            _load(body)
            reads["n"] = 0

        server.on_load = _flip_after_load

        real_request = server.request

        async def request(method: str, url: str, **kwargs: object) -> _Resp:
            resp = await real_request(method, url, **kwargs)  # type: ignore[arg-type]
            if method == "GET" and urlparse(url).path == "/models" and server.models[0]["status"]["value"] == "loading":
                reads["n"] += 1
                if reads["n"] >= 2:
                    server.models[0]["status"] = {"value": "loaded"}
            return resp

        server.request = request  # type: ignore[method-assign]
        assert await _provider().load_model("demo:Q4") is True
        assert server.models[0]["status"]["value"] == "loaded"

    async def test_load_ignores_num_ctx_and_still_loads(
        self, server: _Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.models = [_model("demo:Q4", "unloaded")]

        def _load(body: dict[str, object]) -> None:
            assert body == {"model": "demo:Q4"}
            server.models[0]["status"] = {"value": "loaded"}

        server.on_load = _load
        with caplog.at_level("WARNING"):
            assert await _provider().load_model("demo:Q4", num_ctx=4096) is True
        assert "num_ctx is ignored" in caplog.text

    async def test_invalid_name_never_hits_the_network(self, server: _Server) -> None:
        assert await _provider().load_model("../secret") is False
        assert await _provider().load_model("/models/x") is False
        assert await _provider().delete_model("has space") is False
        assert server.calls == []

    async def test_failed_load_returns_false(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "unloaded")]

        def _load(_body: dict[str, object]) -> None:
            server.models[0]["status"] = {"value": "loading", "failed": True}

        server.on_load = _load
        assert await _provider().load_model("demo:Q4") is False

    async def test_load_times_out(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "loading")]
        provider = _provider(load_timeout=-1)
        assert await provider.load_model("demo:Q4") is False

    async def test_already_running_still_waits_until_loaded(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "loading")]
        server.action_body = {"success": False, "error": {"message": "already running"}}

        async def request(method: str, url: str, **kwargs: object) -> _Resp:
            path = urlparse(url).path
            server.calls.append({"method": method, "path": path, "url": url, "headers": {}, "json": kwargs.get("json"), "params": kwargs.get("params")})
            if path == "/health":
                return _Resp(200, {"status": "ok"})
            if path == "/props":
                return _Resp(200, server.props)
            if path == "/models/load":
                server.models[0]["status"] = {"value": "loaded"}
                return _Resp(200, server.action_body)
            return _Resp(200, {"data": server.models})

        server.request = request  # type: ignore[method-assign]
        assert await _provider().load_model("demo:Q4") is True

    async def test_load_unloads_other_occupying_models(self, server: _Server) -> None:
        server.models = [_model("old:Q4", "loaded"), _model("new:Q4", "unloaded")]
        unloaded: list[str] = []

        def _unload(body: dict[str, object]) -> None:
            unloaded.append(str(body["model"]))
            server.models[0]["status"] = {"value": "unloaded"}

        def _load(body: dict[str, object]) -> None:
            assert body == {"model": "new:Q4"}
            server.models[1]["status"] = {"value": "loaded"}

        server.on_unload = _unload
        server.on_load = _load
        assert await _provider().load_model("new:Q4") is True
        assert unloaded == ["old:Q4"]


# ── delete and pull ───────────────────────────────────────────────────────────


class TestDeleteAndPull:
    async def test_delete_requires_can_remove(self, server: _Server, caplog: pytest.LogCaptureFixture) -> None:
        server.models = [_model("preset:Q4", "unloaded", can_remove=False)]
        with caplog.at_level("ERROR"):
            assert await _provider().delete_model("preset:Q4") is False
        assert "not in the llama.cpp cache" in caplog.text
        assert _paths(server, "DELETE", "/models") == []

    async def test_delete_cache_entry_uses_query(self, server: _Server) -> None:
        server.models = [_model("ggml-org/demo:Q4_K_M", "unloaded", can_remove=True)]
        assert await _provider().delete_model("ggml-org/demo:Q4_K_M") is True
        deleted = _paths(server, "DELETE", "/models")
        assert deleted[0]["params"] == {"model": "ggml-org/demo:Q4_K_M"}

    async def test_delete_false_when_router_rejects(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "unloaded", can_remove=True)]
        server.action_body = {"success": False}
        assert await _provider().delete_model("demo:Q4") is False

    async def test_pull_waits_until_download_finishes(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "downloading")]
        gets = {"n": 0}

        real = server.request

        async def request(method: str, url: str, **kwargs: object) -> _Resp:
            if method == "GET" and urlparse(url).path == "/models":
                gets["n"] += 1
                if gets["n"] >= 2:
                    server.models[0]["status"] = {"value": "downloaded"}
            return await real(method, url, **kwargs)  # type: ignore[arg-type]

        server.request = request  # type: ignore[method-assign]
        assert await _provider().pull_model("demo:Q4") is True
        posted = _paths(server, "POST", "/models")
        assert posted[0]["json"] == {"model": "demo:Q4"}

    async def test_pull_incomplete_and_failed_are_failures(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "incomplete")]
        assert await _provider().pull_model("demo:Q4") is False
        server.calls.clear()
        server.models = [_model("demo:Q4", "downloaded", failed=True)]
        assert await _provider().pull_model("demo:Q4") is False

    async def test_pull_times_out_while_downloading(self, server: _Server) -> None:
        server.models = [_model("demo:Q4", "downloading")]
        provider = _provider(pull_timeout=-1)
        assert await provider.pull_model("demo:Q4") is False
