"""Known endpoints, and model settings derived from what an endpoint reports.

Almost every service speaks the OpenAI chat-completions protocol (Anthropic and
Gemini included, through their compatibility endpoints), so a preset is only a
base URL, where the key comes from, and a sensible concurrency.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import re
from urllib.parse import urlparse

from familiar.models.discovery import DiscoveredModel
from familiar.models.openai_compat import DEEPSEEK_THINKING_OFF, is_deepseek
from familiar.models.registry import ModelSpec, Provider

LMSTUDIO_THINKING_OFF = {"reasoning_effort": "none"}
FALLBACK_CONTEXT = 32768
MAX_DEFAULT_CLOUD_CONTEXT = 262144  # every step resends the conversation; a 1M window gets expensive
# Output cap for a cloud model whose limit is known: output is billed as generated, so a high cap costs
# nothing until it is used, and a reply cut off at the cap is a whole step wasted. The same as a cloud
# sub-agent's window. A cloud model that reports no limit gets none of ours (max_output_tokens 0, no
# max_tokens sent), so the service's own applies: guessing one above the model's own would be rejected.
CLOUD_MAX_OUTPUT = 131072

# What DeepSeek's /models leaves out, from its pricing page (2026-10). Prices are the peak rate, USD per
# million tokens (off-peak is half), so the cost shown is an upper bound. Thinking is on by default; a
# max_tokens of 131,072 is accepted (measured 2026-10-21, thinking on and off); a request with tools must
# send each earlier reply's reasoning back (adapt_messages).
# The whole 1M window, unlike other cloud models: a cached prefix costs 1/50 of a miss, so resending the
# conversation every step stays cheap (about $0.004 a step at 650K, where a task hands off). A miss is not:
# about $0.20 at 650K (after set_model, or a long pause that lets the cache go).
DEEPSEEK_CONTEXT = 1_000_000
DEEPSEEK_MAX_OUTPUT = CLOUD_MAX_OUTPUT
DEEPSEEK_MODELS = {
    "deepseek-flash": {"vision": True, "price_input": 0.30, "price_cached": 0.006, "price_output": 1.20},
    "deepseek-v4-pro": {"vision": False, "price_input": 1.32, "price_cached": 0.044, "price_output": 3.96},
}
DEEPSEEK_RETIRED = ("deepseek-v4-flash", "deepseek-v4-flash-vision-exp")  # served by deepseek-flash now
# DeepSeek's peak hours (pricing page, 2026-10): Monday to Friday, 01:00-04:00 and 06:00-10:00 UTC; every other
# hour costs half. Chinese public holidays are off-peak too, but not known here, so they are charged at peak.
DEEPSEEK_PEAK_HOURS_UTC = (range(1, 4), range(6, 10))
DEEPSEEK_OFF_PEAK = 0.5


def price_factor(provider: Provider, when: datetime | None = None) -> float:
    """What share of the listed (peak) price a request at *when* costs on *provider*: 0.5 for DeepSeek off-peak."""
    if not is_deepseek(provider.base_url):
        return 1.0
    when = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    peak = when.weekday() < 5 and any(when.hour in hours for hours in DEEPSEEK_PEAK_HOURS_UTC)
    return 1.0 if peak else DEEPSEEK_OFF_PEAK


@dataclass(frozen=True)
class Preset:
    id: str
    label: str
    base_url: str
    api_key_env: str = ""
    max_concurrency: int = 2
    discovery: str = ""
    key_url: str = ""  # where to get a key
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


PRESETS = (
    Preset("lmstudio", "LM Studio", "http://localhost:1234/v1", discovery="lmstudio",
           note="Put the address of the computer running LM Studio, e.g. http://192.168.1.20:1234/v1."),
    Preset("ollama", "Ollama", "http://localhost:11434/v1", max_concurrency=1),
    Preset("openai_compatible", "Other OpenAI-compatible server (llama.cpp, vLLM, …)", "http://localhost:8080/v1"),
    Preset("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
           api_key_env="GEMINI_API_KEY", max_concurrency=1, discovery="gemini",
           key_url="https://aistudio.google.com/apikey"),
    Preset("openai", "OpenAI", "https://api.openai.com/v1", api_key_env="OPENAI_API_KEY",
           key_url="https://platform.openai.com/api-keys"),
    Preset("anthropic", "Anthropic (OpenAI-compatible endpoint)", "https://api.anthropic.com/v1",
           api_key_env="ANTHROPIC_API_KEY", key_url="https://console.anthropic.com/settings/keys",
           note="Uses Anthropic's OpenAI SDK compatibility layer: no prompt caching, reasoning is not streamed."),
    Preset("deepseek", "DeepSeek", "https://api.deepseek.com/v1", api_key_env="DEEPSEEK_API_KEY",
           max_concurrency=8, key_url="https://platform.deepseek.com/api_keys",
           note="Use deepseek-flash (the older deepseek-v4-flash names are retired). Prices are filled in "
                "at the peak rate; requests outside the peak hours are charged at half."),
    Preset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY",
           key_url="https://openrouter.ai/keys"),
    Preset("dashscope", "Qwen (Alibaba Cloud DashScope)", "https://dashscope.aliyuncs.com/compatible-mode/v1",
           api_key_env="DASHSCOPE_API_KEY"),
)


def normalize_base_url(url: str) -> str:
    """Add ``/v1`` to a bare local server address; leave URLs that already name a path alone."""
    url = url.strip().rstrip("/")
    if url.endswith("/v1") or url.count("/") > 2:
        return url
    return url + "/v1"


def chat_models(found: list[DiscoveredModel]) -> list[DiscoveredModel]:
    """The discovered models that can chat (no embedding, speech or image-generation models, nothing retired)."""
    skip = ("embed", "tts", "transcribe", "-image", "imagen", "veo", "lyria", "aqa", "banana")
    return [m for m in found if m.type in ("llm", "vlm") and m.id not in DEEPSEEK_RETIRED
            and not any(s in m.id.lower() for s in skip)]


def spec_from_discovery(found: DiscoveredModel, provider: Provider) -> ModelSpec:
    """Registry settings for a model an endpoint reported."""
    context = found.context_length or min(found.max_context_length or FALLBACK_CONTEXT, FALLBACK_CONTEXT)
    if not provider.is_local():
        context = min(context, MAX_DEFAULT_CLOUD_CONTEXT)
    thinking, thinking_off = "toggle", {}
    if provider.discovery == "lmstudio":
        thinking_off = dict(LMSTUDIO_THINKING_OFF)
    elif provider.discovery == "gemini":
        if found.thinking is False:
            thinking = "never"
        else:  # 2.5 Flash can switch thinking off; later models only turn it down
            thinking_off = {"reasoning_effort": "none" if "2.5-flash" in found.id else "low"}
    # What is loaded changes without us; it is read live (discovery.loaded_models) instead of
    # being written here, where it would go stale in models.yaml.
    notes = ", ".join(x for x in (found.arch, found.quantization) if x)
    spec = ModelSpec(
        name=found.id, provider=provider.name, model_id=found.id, context_length=context,
        thinking=thinking, thinking_off=thinking_off, notes=notes, vision=bool(found.vision),
    )
    if provider.is_local():
        spec.max_output_tokens = min(spec.max_output_tokens, found.max_output_tokens or spec.max_output_tokens)
    else:
        spec.max_output_tokens = min(CLOUD_MAX_OUTPUT, found.max_output_tokens or 0)
    if is_deepseek(provider.base_url):
        spec.context_length = DEEPSEEK_CONTEXT
        spec.max_output_tokens = DEEPSEEK_MAX_OUTPUT
        spec.thinking_off = dict(DEEPSEEK_THINKING_OFF)
        for key, value in DEEPSEEK_MODELS.get(found.id, {}).items():
            setattr(spec, key, value)
    configure_effort(spec, provider)
    return spec


def configure_effort(spec: ModelSpec, provider: Provider) -> None:
    """Conservative, model-specific defaults; never replace an explicitly configured mapping."""
    if not isinstance(spec.effort_levels, dict) or spec.effort_levels or spec.thinking == "never":
        return
    host = urlparse(provider.base_url).hostname or ""
    model = spec.model_id.lower()
    names: list[str] = []
    if is_deepseek(provider.base_url) and model in DEEPSEEK_MODELS:
        spec.effort_levels = {
            "off": {"thinking": {"type": "disabled"}},
            **{name: {"thinking": {"type": "enabled"}, "reasoning_effort": name}
               for name in ("low", "high", "max")},
        }
        spec.default_effort = spec.default_effort or "high"
        return
    if provider.discovery == "lmstudio":
        spec.effort_levels = {"on": {}} if spec.thinking == "always" else {
            "off": {**LMSTUDIO_THINKING_OFF, **spec.thinking_off}, "on": {}}
        spec.default_effort = spec.default_effort or "on"
        return
    if host == "api.openai.com":
        family = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
        if family in ("o1", "o3", "o3-mini", "o4-mini"):
            names = ["low", "medium", "high"]
        elif family == "gpt-5.1":
            names = ["off", "low", "medium", "high"]
        elif family in ("gpt-5", "gpt-5-mini", "gpt-5-nano"):
            names = ["minimal", "low", "medium", "high"]
        elif family in ("gpt-5.2", "gpt-5.4"):
            names = ["off", "low", "medium", "high", "xhigh"]
    elif host == "generativelanguage.googleapis.com":
        if model.startswith("gemini-2.5-flash"):
            names = ["off", "low", "medium", "high"]
        elif model.startswith("gemini-2.5-pro"):
            names = ["low", "medium", "high"]
        elif model.startswith("gemini-3"):
            names = ["low", "high"]  # common supported subset; Flash also supports finer levels
    elif host == "api.anthropic.com":
        if model.startswith(("claude-opus-5", "claude-sonnet-5-5", "claude-haiku-5", "claude-fable-5", "claude-mythos")):
            # Some newer models reject disabled; others require a native effort setting the
            # compatibility layer does not document. Offer only the documented adaptive mode.
            spec.effort_levels = {"on": {"thinking": {"type": "adaptive"}}}
        elif model.startswith(("claude-sonnet-4-6", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5")):
            spec.effort_levels = {"off": {"thinking": {"type": "disabled"}}, "on": {"thinking": {"type": "adaptive"}}}
        elif model.startswith(("claude-3-7-sonnet", "claude-sonnet-4", "claude-opus-4", "claude-haiku-4")):
            spec.effort_levels = {"off": {"thinking": {"type": "disabled"}},
                                  "on": {"thinking": {"type": "enabled", "budget_tokens": 2000}}}
        if spec.effort_levels:
            spec.default_effort = spec.default_effort or "on"
        return
    if names:
        spec.effort_levels = {name: {"reasoning_effort": "none" if name == "off" else name} for name in names}
        spec.default_effort = spec.default_effort or ("medium" if "medium" in names else "high")
        spec.thinking = "toggle" if "off" in names else "always"
        spec.thinking_off = spec.effort_levels.get("off", {})
