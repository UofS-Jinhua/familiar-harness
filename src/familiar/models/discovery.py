"""Discover the models an endpoint serves, with LM Studio metadata when available."""

import time
from dataclasses import dataclass

import httpx

from familiar.models.registry import Provider


@dataclass
class DiscoveredModel:
    """One model reported by an endpoint."""

    id: str
    type: str = "llm"
    loaded: bool | None = None
    context_length: int | None = None
    max_context_length: int | None = None
    tool_use: bool | None = None
    quantization: str = ""
    arch: str = ""
    vision: bool | None = None
    max_output_tokens: int | None = None
    thinking: bool | None = None


_LOADED_TTL = 10.0
_loaded_cache: dict[str, tuple[float, list[DiscoveredModel]]] = {}

# A server that is up answers the TCP handshake in milliseconds, on this computer or across a LAN or
# tailnet; only a server that is off takes long, and Windows spends ~2 s even on a refused loopback
# port. The UI asks several questions of every local server per page load (the model list, what is
# loaded, what `auto` means), so without these a home box that is switched off made it wait ~28 s.
CONNECT_TIMEOUT = 2.0
DOWN_TTL = 15.0  # after a failed connection, answer "unreachable" at once for this long
_down: dict[str, float] = {}


class _Unreachable(Exception):
    """Nothing answered at that address (as opposed to a server that answered with an error)."""


def loaded_models(provider: Provider, timeout: float = 4.0, ttl: float = _LOADED_TTL) -> list[DiscoveredModel]:
    """The models *provider* currently holds in memory, cached for *ttl* seconds.

    LM Studio reports load state; a local server that lists a single model counts
    as holding it. Others return nothing, which callers read as "unknown", not as
    "nothing is loaded".
    """
    cached = _loaded_cache.get(provider.name)
    if cached is not None and time.monotonic() - cached[0] < ttl:
        return cached[1]
    found = [m for m in discover(provider, timeout=timeout) if m.loaded]
    _loaded_cache[provider.name] = (time.monotonic(), found)
    return found


def forget_loaded() -> None:
    """Drop the caches (tests, and right after the user changes what is loaded or starts a server)."""
    _loaded_cache.clear()
    _down.clear()


def _root_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _get_json(url: str, headers: dict[str, str], timeout: float) -> dict | None:
    """The JSON at *url*, or ``None`` if the server answered without it.

    Raises:
        _Unreachable: nothing answered, so asking the same host for another path is pointless.
    """
    try:
        response = httpx.get(url, headers=headers, timeout=httpx.Timeout(timeout, connect=min(timeout, CONNECT_TIMEOUT)))
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise _Unreachable(str(e) or type(e).__name__) from None
    except httpx.TransportError:
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def is_lmstudio(base_url: str, timeout: float = 5.0) -> bool:
    """Return True when *base_url* answers LM Studio's native ``/api/v0/models``."""
    try:
        data = _get_json(_root_url(base_url) + "/api/v0/models", {}, timeout)
    except _Unreachable:
        return False
    return bool(data and isinstance(data.get("data"), list))


def _discover_gemini(provider: Provider, key: str, timeout: float) -> list[DiscoveredModel] | None:
    """Gemini's native model list, which (unlike its OpenAI-compatible one) reports token limits.

    Listing models does not count against the generation quota.
    """
    base = provider.base_url.rstrip("/")
    root = base[: -len("/openai")] if base.endswith("/openai") else base
    data = _get_json(f"{root}/models?pageSize=1000", {"x-goog-api-key": key}, timeout)
    if data is None:
        return None
    return [
        DiscoveredModel(
            id=m["name"].removeprefix("models/"), type="vlm", context_length=m.get("inputTokenLimit"),
            max_context_length=m.get("inputTokenLimit"), tool_use=True, vision=True,
            max_output_tokens=m.get("outputTokenLimit"), thinking=m.get("thinking"),
        )
        for m in data.get("models", [])
        if "generateContent" in (m.get("supportedGenerationMethods") or [])
    ]


def _one_per_model(found: list[DiscoveredModel]) -> list[DiscoveredModel]:
    """Leave out a model LM Studio also lists as a loaded instance of itself.

    A model loaded under a variant id ("name@iq3_xxs", or "name:2" for a second instance) is listed twice:
    the instance, loaded with its context length, and the model's own id, "not-loaded" and with no context
    of its own -- one file, which then showed up as two models, the second at the fallback 32K. While an
    instance is loaded, only the instance is listed; unloaded, the model's own id is.
    """
    loaded = [m for m in found if m.loaded]
    return [m for m in found if m.loaded or not any(
        (i.id.startswith(m.id + "@") or i.id.startswith(m.id + ":")) and i.quantization == m.quantization
        and i.arch == m.arch for i in loaded)]


def discover(provider: Provider, timeout: float = 10.0) -> list[DiscoveredModel]:
    """List models on *provider*; raise ``ConnectionError`` if it cannot be reached.

    A provider that could not be reached is not asked again for ``DOWN_TTL`` seconds.
    """
    failed_at = _down.get(provider.base_url)
    if failed_at is not None and time.monotonic() - failed_at < DOWN_TTL:
        raise ConnectionError(f"could not list models at {provider.base_url}: not reachable a moment ago")
    try:
        found = _discover(provider, timeout)
    except _Unreachable as e:
        _down[provider.base_url] = time.monotonic()
        raise ConnectionError(f"could not list models at {provider.base_url}: {e}") from None
    _down.pop(provider.base_url, None)
    return found


def _discover(provider: Provider, timeout: float) -> list[DiscoveredModel]:
    headers = dict(provider.headers)
    key = provider.resolve_api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if provider.discovery == "gemini":
        found = _discover_gemini(provider, key, timeout)
        if found is not None:
            return found
    if provider.discovery == "lmstudio":
        data = _get_json(_root_url(provider.base_url) + "/api/v0/models", headers, timeout)
        if data is not None:
            return _one_per_model([
                DiscoveredModel(
                    id=m["id"],
                    type=m.get("type", "llm"),
                    loaded=m.get("state") == "loaded",
                    context_length=m.get("loaded_context_length"),
                    max_context_length=m.get("max_context_length"),
                    tool_use="tool_use" in (m.get("capabilities") or []),
                    quantization=m.get("quantization", ""),
                    arch=m.get("arch", ""),
                    vision=m.get("type") == "vlm",
                )
                for m in data.get("data", [])
            ])
    data = _get_json(provider.base_url.rstrip("/") + "/models", headers, timeout)
    if data is None:
        raise ConnectionError(f"could not list models at {provider.base_url}")
    entries = [m for m in data.get("data", []) if isinstance(m, dict) and "id" in m]
    # A local server that lists exactly one model (llama-server, Strata and the like) serves that one,
    # so it is loaded whenever the server answers; with several listed (llama-swap, Ollama) or a cloud
    # service, load state stays unknown unless an entry says so itself.
    only_one = len(entries) == 1 and provider.is_local()
    return [_openai_entry(m, only_one) for m in entries]


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _openai_entry(m: dict, only_one: bool) -> DiscoveredModel:
    """One entry of an OpenAI-style ``/models`` list, with what some servers add to the bare id.

    Read, when present: the context the model was loaded with (``context_length``, vLLM's
    ``max_model_len``, ``meta.n_ctx``; never ``n_ctx_train``, which is what it was trained on),
    image input (``architecture.input_modalities``) and load state (``status.value``, as llama-swap
    and llama-server's router report it).
    """
    meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
    context = (_positive_int(m.get("context_length")) or _positive_int(m.get("max_model_len"))
               or _positive_int(meta.get("n_ctx")))
    arch = m.get("architecture")
    modalities = arch.get("input_modalities") if isinstance(arch, dict) else None
    vision = ("image" in modalities) if isinstance(modalities, list) else None
    status = m.get("status")
    state = status.get("value") if isinstance(status, dict) else status if isinstance(status, str) else None
    loaded = True if state == "loaded" else False if state in ("unloaded", "not-loaded") else (True if only_one else None)
    return DiscoveredModel(
        id=str(m["id"]).removeprefix("models/"), type="vlm" if vision else "llm", loaded=loaded,
        context_length=context, max_context_length=_positive_int(m.get("max_context_length")) or context,
        vision=vision,
    )
