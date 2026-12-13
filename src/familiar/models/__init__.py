"""Model registry, discovery, and chat clients."""

from familiar.models.openai_compat import OpenAICompatClient
from familiar.models.registry import Registry, RegistryError, Resolved


def make_client(resolved: Resolved, window: int = 0) -> OpenAICompatClient:
    """Return a chat client for a resolved model, for a conversation of at most *window* tokens (0: the model's)."""
    if resolved.provider.type == "openai_compatible":
        return OpenAICompatClient(resolved.provider, resolved.model, window)
    raise RegistryError(f"unsupported provider type {resolved.provider.type!r}")


__all__ = ["OpenAICompatClient", "Registry", "RegistryError", "Resolved", "make_client"]
