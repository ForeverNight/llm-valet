"""WebUI behavior for the llama.cpp provider badge, warnings, context, and delete."""

from __future__ import annotations

import json
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from tests.ui.conftest import _config_response, _models_response

pytestmark = pytest.mark.ui

_MODEL = "ggml-org/demo:Q4_K_M"


def _status(provider: dict[str, Any]) -> dict[str, Any]:
    base = {
        "running": True,
        "model_loaded": False,
        "model_name": None,
        "memory_used_mb": None,
        "size_vram_mb": None,
        "loaded_context_length": None,
        "overcommit": False,
        "server_role": "router",
        "models_autoload": False,
        "memory_supported": False,
        "name": "llamacpp",
        "endpoint": "http://127.0.0.1:9931",
    }
    base.update(provider)
    return {
        "provider": base,
        "metrics": {
            "memory": {"total_mb": 16384, "used_mb": 8192, "used_pct": 50.0, "pressure": "normal"},
            "cpu": {"used_pct": 5.0, "core_count": 8},
            "gpu": {
                "available": False,
                "vram_total_mb": None,
                "vram_used_mb": None,
                "vram_used_pct": None,
                "compute_pct": None,
            },
            "disk": {
                "path": "/",
                "total_mb": 200000,
                "used_mb": 50000,
                "free_mb": 150000,
                "used_pct": 25.0,
            },
            "timestamp": 1776350000.0,
        },
        "watchdog": {"state": "running", "last_reason": ""},
        "version": "1.0.0",
        "security": {"lan_exposed": False, "auth_enabled": False},
    }


def _install(page: Page, provider: dict[str, Any], captured: dict[str, Any]) -> None:
    models = [{"name": _MODEL, "size_mb": 0, "context_length": 8192}]

    def _json(route, body: dict[str, Any]) -> None:
        route.fulfill(content_type="application/json", body=json.dumps(body))

    page.route("**/status", lambda route: _json(route, _status(provider)))
    page.route("**/config", lambda route: _json(route, _config_response()))

    def _models(route) -> None:
        if route.request.method == "DELETE":
            captured["delete_url"] = route.request.url
            _json(route, {"ok": True, "action": "delete", "model": _MODEL})
            return
        _json(route, _models_response(models))

    page.route("**/models**", _models)

    def _load(route) -> None:
        captured["load_body"] = route.request.post_data
        _json(route, {"ok": True, "action": "load", "model": _MODEL})

    page.route("**/load", _load)


def _open(page: Page, base_url: str) -> None:
    page.goto(f"{base_url}/index.html")
    expect(page.locator("#provider-badge")).to_have_text("LLAMA.CPP")


class TestLlamaCppWebUI:
    def test_badge_autoload_warning_and_disabled_context(
        self, page: Page, static_server: str
    ) -> None:
        captured: dict[str, Any] = {}
        _install(page, {"models_autoload": True, "server_role": "router"}, captured)
        _open(page, static_server)

        badge = page.locator("#provider-badge")
        expect(badge).to_have_text("LLAMA.CPP")
        expect(page.locator("#pv-endpoint")).to_have_text("http://127.0.0.1:9931")
        endpoint_title = page.locator("#pv-endpoint").get_attribute("title") or ""
        assert "llama_url" in endpoint_title
        warn = page.locator("#provider-warn")
        expect(warn).to_be_visible()
        assert "models_autoload" in (warn.text_content() or "")
        assert "--no-models-autoload" in (warn.text_content() or "")

        page.wait_for_selector(f'#model-select option[value="{_MODEL}"]', state="attached")
        page.select_option("#model-select", _MODEL)
        ctx = page.locator("#ctx-select")
        expect(ctx).to_be_disabled()
        assert "llama_ctx_size" in (ctx.get_attribute("title") or "")

        with page.expect_request(
            lambda request: request.method == "POST" and request.url.endswith("/load")
        ) as posted:
            page.locator("#btn-load").click()
        assert "num_ctx" not in (posted.value.post_data or "")

    def test_instance_warning(self, page: Page, static_server: str) -> None:
        _install(page, {"server_role": "instance", "models_autoload": None}, {})
        _open(page, static_server)
        warn = page.locator("#provider-warn")
        expect(warn).to_be_visible()
        assert "router mode" in (warn.text_content() or "")

    def test_delete_uses_query_and_shows_slash_id(self, page: Page, static_server: str) -> None:
        captured: dict[str, Any] = {}
        _install(page, {}, captured)
        _open(page, static_server)
        page.click("#mgmt-header")
        expect(page.locator("#mgmt-model-list")).to_contain_text(_MODEL)
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_request(lambda request: request.method == "DELETE") as deleted:
            page.locator("#mgmt-model-list button").click()
        url = deleted.value.url
        assert "model=" in url
        assert "%2F" in url
        assert captured["delete_url"] == url
