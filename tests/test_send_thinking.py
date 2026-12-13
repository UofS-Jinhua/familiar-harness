"""Qwen4 gets its earlier replies back with the thinking they were written with.

Measured on Qwen4 35B-A3B at `xhigh` (2026-12-10): its template writes a reply sent without its thinking as
`<think></think>`, and after a few of those the model stopped thinking: 78-97% of the steps of seven runs.
"""

import pytest
from scripted_server import _chunk

from familiar.agent import Agent
from familiar.models.openai_compat import OpenAICompatClient, sends_thinking
from familiar.models.registry import ModelSpec, Provider, Registry

LOCAL = Provider(name="strata", base_url="http://localhost:8080/v1")
DEEPSEEK = Provider(name="deepseek", base_url="https://api.deepseek.com/v1")


def spec(model_id: str, **fields) -> ModelSpec:
    return ModelSpec(name="m", provider="strata", model_id=model_id, **fields)


@pytest.mark.parametrize("model_id, sent", [
    ("qwen4-35b-a3b-custom-ud-iq4_xs", True),
    ("Qwen/Qwen4-35B-A3B", True),
    ("acme-qwen_4-35b", True),
    ("acme-qwen3.8-27b", False),
    ("qwen4.5-35b", False),  # not known
    ("qwen40b", False),
    ("llama-4-scout", False),
])
def test_which_models_get_their_thinking_back(model_id, sent):
    assert sends_thinking(spec(model_id), LOCAL) is sent


def test_the_models_own_setting_decides_but_not_for_deepseek():
    assert sends_thinking(spec("qwen4-35b", send_thinking=False), LOCAL) is False
    assert sends_thinking(spec("some-model", send_thinking=True), LOCAL) is True
    assert sends_thinking(spec("deepseek-flash", send_thinking=False), DEEPSEEK) is True  # a 400 without it


def test_the_setting_is_kept_in_the_file_and_checked(tmp_path, registry):
    registry.models["test"].send_thinking = False
    registry.save(tmp_path / "models.yaml")
    assert Registry.load(tmp_path / "models.yaml").models["test"].send_thinking is False
    registry.models["test"].send_thinking = "yes"
    assert any("send_thinking" in problem for problem in registry.problems())


def replies(request: dict) -> list[dict]:
    return [m for m in request["messages"] if m["role"] == "assistant"]


def test_a_task_on_qwen4_sends_each_replys_thinking_back_and_only_appends(llm, registry, project):
    registry.models["test"].model_id = "qwen4-35b-a3b"
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], reasoning="look around first")
    llm.add_tool_calls([("Glob", {"pattern": "*.md"})])  # it did not think
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], reasoning="nothing to do")
    assert Agent(registry, project).run("look").success
    assert [m.get("reasoning_content") for m in replies(llm.requests[2])] == ["look around first", ""]
    for before, after in zip(llm.requests, llm.requests[1:]):
        assert after["messages"][: len(before["messages"])] == before["messages"]


@pytest.mark.parametrize("cut", ["guard", "length"])
def test_thinking_that_was_cut_off_is_not_sent_back(llm, registry, project, cut):
    registry.models["test"].model_id = "qwen4-35b-a3b"
    if cut == "guard":
        llm.add_loop("The buffer is built before the index, so the index is read after the buffer is built, and ")
    else:
        llm.add_stream([_chunk({"reasoning_content": "First, the buffer."}), _chunk({}, "length"),
                        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 16000}}])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], reasoning="nothing to do")
    assert Agent(registry, project).run("look").success
    assert llm.requests[1:] and all(not m.get("reasoning_content") for r in llm.requests for m in replies(r))


def test_the_request_for_a_task_without_thinking_still_has_the_earlier_thinking():
    """The handoff notes are asked for with thinking off, at the end of the same cached conversation."""
    history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "ok", "reasoning_content": "why"}]
    client = OpenAICompatClient(LOCAL, spec("qwen4-35b", thinking_off={"reasoning_effort": "off"}))
    try:
        on, off = (client.build_payload(history, [], thinking, None) for thinking in (True, False))
    finally:
        client.close()
    assert off["reasoning_effort"] == "off" and on["messages"] == off["messages"]
    assert off["messages"][1]["reasoning_content"] == "why"


ENGLISH, CHINESE = "The buffer is built first. ", "先建好缓冲区，再建索引。"  # 27 characters, 9 tokens; 12, about 10


@pytest.mark.parametrize("sentence, times, window, kept", [
    (ENGLISH, 1700, 262_144, True),  # about 15,300 tokens
    (ENGLISH, 1800, 262_144, False),
    (CHINESE, 1400, 262_144, True),  # about 14,600
    (CHINESE, 1600, 262_144, False),
    (ENGLISH, 1700, 1_000_000, True),
    (ENGLISH, 1800, 1_000_000, False),  # a larger window does not raise it
    (ENGLISH, 200, 32_768, True),  # a sub-agent's window: 2,048 tokens
    (ENGLISH, 250, 32_768, False),
])
def test_only_thinking_that_is_not_too_long_is_sent_back(sentence, times, window, kept):
    """Measured on a voxel-palace run: a few replies thought for up to 32,000 tokens, and filled the context."""
    thinking = sentence * times
    reply = {"role": "assistant", "content": "ok", "reasoning_content": thinking}
    history = [{"role": "user", "content": "go"}, reply]
    for provider, sent in ((LOCAL, thinking if kept else ""), (DEEPSEEK, thinking)):
        client = OpenAICompatClient(provider, spec("qwen4-35b", context_length=window))
        try:
            messages = client.build_payload(history, [], True, None)["messages"]
        finally:
            client.close()
        assert messages[1]["reasoning_content"] == sent
    assert history[1]["reasoning_content"] == thinking


@pytest.mark.parametrize("cap, kept", [(0, True), (16_384, False)])
def test_the_window_is_the_one_the_agent_was_given(llm, registry, project, cap, kept):
    """A sub-agent runs on the same model with a smaller window."""
    registry.models["test"].model_id, registry.models["test"].context_length = "qwen4-35b-a3b", 262_144
    thinking = " ".join(f"Step {n} reads module {n}." for n in range(200))  # about 1,600 tokens; 16,384 / 16 is 1,024
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], reasoning=thinking)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    assert Agent(registry, project, context_limit=cap).run("look").success
    assert [m["reasoning_content"] for m in replies(llm.requests[1])] == [thinking if kept else ""]
