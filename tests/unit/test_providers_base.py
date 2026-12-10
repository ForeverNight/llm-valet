"""Tests for providers/base.py dataclasses and ABC contract."""

from llm_valet.providers.base import ModelInfo, ProviderStatus, default_model_name_ok
from llm_valet.providers.llamacpp import LlamaCppProvider
from llm_valet.providers.ollama import OllamaProvider


def test_provider_status_fields() -> None:
    s = ProviderStatus(running=True, model_loaded=True, model_name="llama3", memory_used_mb=4096)
    assert s.running is True
    assert s.model_loaded is True
    assert s.model_name == "llama3"
    assert s.memory_used_mb == 4096


def test_provider_status_optional_fields() -> None:
    s = ProviderStatus(running=False, model_loaded=False, model_name=None, memory_used_mb=None)
    assert s.model_name is None
    assert s.memory_used_mb is None


def test_provider_status_size_vram_mb_defaults_none() -> None:
    """size_vram_mb is optional — absent from providers that don't expose VRAM split."""
    s = ProviderStatus(running=True, model_loaded=True, model_name="llama3", memory_used_mb=4096)
    assert s.size_vram_mb is None


def test_provider_status_size_vram_mb_present() -> None:
    """When Ollama /api/ps returns size_vram, the field is populated."""
    s = ProviderStatus(
        running=True,
        model_loaded=True,
        model_name="llama3",
        memory_used_mb=6144,
        size_vram_mb=4096,
    )
    assert s.size_vram_mb == 4096
    assert s.memory_used_mb == 6144


def test_provider_status_llama_fields_default_none() -> None:
    """New llama-server fields stay null so existing constructors and /status keep working."""
    s = ProviderStatus(running=True, model_loaded=False, model_name=None, memory_used_mb=None)
    assert s.server_role is None
    assert s.models_autoload is None
    assert s.memory_supported is None


def test_provider_status_loaded_context_length_defaults_none() -> None:
    """loaded_context_length is None when not populated (no model loaded)."""
    s = ProviderStatus(running=True, model_loaded=False, model_name=None, memory_used_mb=None)
    assert s.loaded_context_length is None


def test_provider_status_loaded_context_length_present() -> None:
    """When Ollama /api/ps returns context_length, the field is populated."""
    s = ProviderStatus(
        running=True,
        model_loaded=True,
        model_name="qwen3.5:0.8b",
        memory_used_mb=2013,
        size_vram_mb=2013,
        loaded_context_length=4096,
    )
    assert s.loaded_context_length == 4096


def test_model_info_fields() -> None:
    m = ModelInfo(name="qwen3.5:latest", size_mb=8141, context_length=32768)
    assert m.name == "qwen3.5:latest"
    assert m.size_mb == 8141
    assert m.context_length == 32768


def test_model_info_no_context() -> None:
    m = ModelInfo(name="llama3.2:1b", size_mb=1200, context_length=None)
    assert m.context_length is None


def test_default_model_name_rejects_slash_and_accepts_ollama_tags() -> None:
    assert default_model_name_ok("qwen3.5:0.8b") is True
    assert default_model_name_ok("ggml-org/demo:Q4_K_M") is False
    assert OllamaProvider().validate_model_name("qwen3.5:0.8b") is True
    assert OllamaProvider().validate_model_name("ggml-org/demo:Q4_K_M") is False


def test_llamacpp_model_name_accepts_catalog_ids_and_rejects_paths() -> None:
    provider = LlamaCppProvider()
    assert provider.validate_model_name("ggml-org/gemma-3-4b-it-GGUF:Q4_K_M") is True
    assert provider.validate_model_name("..") is False
    assert provider.validate_model_name("/etc/passwd") is False
    assert provider.validate_model_name("org//repo:Q4") is False
    assert provider.validate_model_name("has space") is False
    assert provider.validate_model_name("a\\b") is False
