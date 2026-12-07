"""DeepSeek's API: reasoning sent back with tools, its own thinking switch, and what its model list leaves out."""

import pytest

from familiar.agent import Agent
from familiar.models import make_client
from familiar.models.discovery import DiscoveredModel
from familiar.models.openai_compat import OpenAICompatClient
from familiar.models.presets import (
    LMSTUDIO_THINKING_OFF,
    chat_models,
    spec_from_discovery,
)
from familiar.models.registry import ModelSpec, Provider
from familiar.models.types import ModelError

DEEPSEEK = Provider(name="deepseek", base_url="https://api.deepseek.com/v1", api_key_env="DEEPSEEK_API_KEY")

HISTORY = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": "", "reasoning_content": "read it first",
     "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "x = 1"},
    # A reply written by a local model before the task moved to DeepSeek, or with thinking off.
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c2", "type": "function", "function": {"name": "Glob", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c2", "content": "a.py"},
]


def payload(provider: Provider, thinking: bool = True, **model) -> dict:
    spec = ModelSpec(name="m", provider=provider.name, model_id="deepseek-flash", **model)
    client = OpenAICompatClient(provider, spec)
    try:
        return client.build_payload(HISTORY, [], thinking, None)
    finally:
        client.close()


def assistants(body: dict) -> list[dict]:
    return [m for m in body["messages"] if m["role"] == "assistant"]


def test_deepseek_gets_every_replys_reasoning_back():
    """With tools, DeepSeek answers 400 unless each earlier reply carries reasoning_content."""
    first, second = assistants(payload(DEEPSEEK))
    assert first["reasoning_content"] == "read it first"
    assert second["reasoning_content"] == ""
    assert "reasoning_content" not in HISTORY[4]  # the stored conversation is never changed


def test_other_servers_never_see_the_stored_reasoning():
    local = Provider(name="lmstudio", base_url="http://localhost:1234/v1")
    reseller = Provider(name="openrouter", base_url="https://openrouter.ai/api/v1")
    for provider in (local, reseller):
        assert all("reasoning_content" not in m for m in assistants(payload(provider)))
    assert HISTORY[2]["reasoning_content"] == "read it first"


def test_a_local_task_sends_the_same_requests_as_before(llm, registry, project):
    """The reasoning now kept in the conversation must not reach a local server: same prefix, same cache."""
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], reasoning="look around first")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], reasoning="nothing to do")
    result = Agent(registry, project).run("look")
    assert result.success
    sent = [m for r in llm.requests for m in r["messages"]]
    assert sent and all("reasoning_content" not in m for m in sent)
    assert llm.requests[1]["messages"][: len(llm.requests[0]["messages"])] == llm.requests[0]["messages"]


def test_thinking_off_on_deepseek():
    assert payload(DEEPSEEK, thinking=False)["thinking"] == {"type": "disabled"}
    assert "thinking" not in payload(DEEPSEEK, thinking=True)
    # A model's own setting wins over the fallback for DeepSeek models added before the preset knew it.
    assert payload(DEEPSEEK, thinking=False, thinking_off={"reasoning_effort": "none"})["reasoning_effort"] == "none"
    assert "thinking" not in payload(DEEPSEEK, thinking=False, thinking_off={"reasoning_effort": "none"})


def test_deepseek_models_get_what_their_list_leaves_out():
    found = [DiscoveredModel(id=i) for i in ("deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash",
                                             "deepseek-v4-flash-vision-exp")]
    assert [m.id for m in chat_models(found)] == ["deepseek-flash", "deepseek-v4-pro"]  # the retired names go

    flash = spec_from_discovery(found[0], DEEPSEEK)
    assert flash.vision and flash.thinking == "toggle" and flash.thinking_off == {"thinking": {"type": "disabled"}}
    assert flash.context_length == 1_000_000 and flash.max_output_tokens == 131072  # cache hits make 1M cheap
    assert (flash.price_input, flash.price_cached, flash.price_output) == (0.30, 0.006, 1.20)
    pro = spec_from_discovery(found[1], DEEPSEEK)
    assert not pro.vision and pro.price_output == 3.96

    local = Provider(name="lmstudio", base_url="http://localhost:1234/v1", discovery="lmstudio")
    qwen = spec_from_discovery(DiscoveredModel(id="qwen", context_length=65536), local)
    assert qwen.thinking_off == LMSTUDIO_THINKING_OFF and qwen.max_output_tokens == 16384
    assert qwen.price_cached == 0.0 and not qwen.vision
    assert spec_from_discovery(DiscoveredModel(id="q", max_output_tokens=65536), local).max_output_tokens == 16384

    # A cloud model gets the output limit it reports, up to 128K; one that reports none gets no cap of ours.
    cloud = Provider(name="gemini", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                     discovery="gemini")
    for reported, cap in ((65536, 65536), (1_000_000, 131072), (None, 0)):
        assert spec_from_discovery(DiscoveredModel(id="g", max_output_tokens=reported), cloud).max_output_tokens == cap


@pytest.mark.parametrize("reason", ["insufficient_system_resource", "aborted"])
def test_a_reply_the_server_broke_off_is_retried(llm, registry, reason):
    llm.add_tool_calls([("Glob", {"pattern": "*"})], finish=reason)
    with pytest.raises(ModelError) as caught:
        make_client(registry.resolve()).chat([{"role": "user", "content": "x"}], tools=[])
    assert caught.value.retryable and reason in str(caught.value)


def test_cached_input_is_priced_on_its_own(llm, registry, project):
    model = registry.models["test"]
    model.price_input, model.price_cached, model.price_output = 0.30, 0.006, 1.20
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=1000, cached_tokens=800)
    events = []
    Agent(registry, project, on_event=events.append).run("x")
    usage = next(e for e in events if e["type"] == "usage")
    assert usage["cached_tokens"] == 800
    assert usage["cost"] == pytest.approx((200 * 0.30 + 800 * 0.006 + 20 * 1.20) / 1e6)

    model.price_cached = 0.0  # unset: cached input costs what any input does
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=1000, cached_tokens=800)
    events.clear()
    Agent(registry, project, on_event=events.append).run("x")
    assert next(e for e in events if e["type"] == "usage")["cost"] == pytest.approx((1000 * 0.30 + 20 * 1.20) / 1e6)
