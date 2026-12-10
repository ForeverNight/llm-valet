import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

# Ollama model tags. Slash is excluded: llama.cpp catalog ids override this.
_OLLAMA_MODEL_RE = re.compile(r"^[a-zA-Z0-9:._-]{1,200}$")


def default_model_name_ok(name: str) -> bool:
    """Return True for an Ollama-safe model name."""
    return isinstance(name, str) and _OLLAMA_MODEL_RE.fullmatch(name) is not None


@dataclass
class ProviderStatus:
    running: bool
    model_loaded: bool
    model_name: str | None
    memory_used_mb: int | None
    # VRAM portion of model memory (Ollama /api/ps size_vram)
    size_vram_mb: int | None = None
    # active context window (Ollama /api/ps context_length)
    loaded_context_length: int | None = None
    # llama-server: "router" or "instance". None for providers that have no role.
    server_role: str | None = None
    # llama-server router models_autoload. None when the server does not report it.
    models_autoload: bool | None = None
    # True when the router was started with --models-memory-margin and reports memory.
    memory_supported: bool | None = None


@dataclass
class ModelInfo:
    name: str
    size_mb: int
    context_length: int | None


class LLMProvider(ABC):
    def validate_model_name(self, name: str) -> bool:
        """Reject names that must not be sent to the provider or put in a URL."""
        return default_model_name_ok(name)

    @abstractmethod
    async def start(self) -> bool: ...

    @abstractmethod
    async def stop(self) -> bool: ...

    @abstractmethod
    async def pause(self) -> bool: ...

    @abstractmethod
    async def resume(self) -> bool: ...

    @abstractmethod
    async def status(self) -> ProviderStatus: ...

    @abstractmethod
    async def health_check(self) -> bool: ...

    @abstractmethod
    async def list_models(self) -> list[ModelInfo]: ...

    @abstractmethod
    async def load_model(self, model_name: str, num_ctx: int | None = None) -> bool: ...

    @abstractmethod
    async def delete_model(self, model_name: str) -> bool: ...

    @abstractmethod
    async def force_pause(self) -> bool: ...

    @abstractmethod
    async def pull_model(self, model_name: str) -> bool: ...
