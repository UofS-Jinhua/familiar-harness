"""Streaming client for OpenAI-compatible chat-completions endpoints.

Works with LM Studio, Ollama, vLLM, llama.cpp and hosted OpenAI-compatible
APIs. Handles the non-standard ``reasoning_content`` stream, tool-call deltas,
per-request thinking toggles, and tool calls that a model wrote as plain text.
"""

import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from familiar.models.limiter import provider_slot
from familiar.models.registry import ModelSpec, Provider, effort_levels, select_effort
from familiar.models.thinking import ThinkingGuard
from familiar.models.types import (
    Cancelled,
    ChatResponse,
    ContextOverflowError,
    ModelError,
    ToolCall,
    Usage,
)

DeltaCallback = Callable[[str, str], None]
# A reply the server itself broke off (DeepSeek: out of capacity, or interrupted) is not the model's answer.
SERVER_ABORTS = ("insufficient_system_resource", "aborted")

_OVERFLOW = re.compile(
    r"context (length|window|size)|n_ctx|too many tokens|exceeds? the (maximum|context)|context.*overflow",
    re.IGNORECASE,
)
_TOOL_CALL_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_XML_FUNCTION = re.compile(r"<function=([\w.-]+)>(.*?)</function>", re.DOTALL)
_XML_PARAMETER = re.compile(r"<parameter=([\w.-]+)>\n?(.*?)\n?</parameter>", re.DOTALL)


def _new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def _parse_json_call(text: str, tool_names: set[str] | None) -> ToolCall | None:
    """A JSON call object; any name when *tool_names* is ``None``."""
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("name"), str) or not obj["name"]:
        return None
    if tool_names is not None and obj["name"] not in tool_names:
        return None
    args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        return ToolCall(_new_call_id(), obj["name"], args)
    return ToolCall(_new_call_id(), obj["name"], json.dumps(args, ensure_ascii=False))


def _call_key(call: ToolCall) -> tuple[str, str]:
    """A call's name and arguments, spelled alike whatever the spacing and key order."""
    try:
        return call.name, json.dumps(json.loads(call.arguments), sort_keys=True, ensure_ascii=False)
    except ValueError:
        return call.name, call.arguments


def _parse_xml_call(text: str, tool_names: set[str] | None) -> ToolCall | None:
    match = _XML_FUNCTION.search(text)
    if not match or (tool_names is not None and match.group(1) not in tool_names):
        return None
    args = {name: value for name, value in _XML_PARAMETER.findall(match.group(2))}
    return ToolCall(_new_call_id(), match.group(1), json.dumps(args, ensure_ascii=False))


def extract_text_tool_calls(content: str, tool_names: set[str]) -> tuple[list[ToolCall], str]:
    """Recover tool calls a model wrote into its text instead of the API field.

    Understands Hermes/Qwen ``<tool_call>{json}</tool_call>`` blocks, the
    Qwen3-Coder ``<function=...><parameter=...>`` XML form, and a reply that is
    nothing but one JSON call object. Inside a ``<tool_call>`` block any name is taken, so a call to a tool
    this agent does not have gets the loop's "unknown tool" answer: measured, a read-only reviewer wrote
    ``<tool_call><function=Bash>...`` six times, each dropped without a word, and its last such reply ended
    the review as its "summary". A bare JSON object counts only with a name in *tool_names*.

    Returns:
        The recovered calls and the content with those blocks removed.
    """
    calls: list[ToolCall] = []
    for block in _TOOL_CALL_BLOCK.findall(content):
        call = _parse_json_call(block, None) or _parse_xml_call(block, None)
        if call is not None:
            calls.append(call)
    if calls:
        return calls, _TOOL_CALL_BLOCK.sub("", content).strip()
    stripped = content.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    if stripped.startswith("{"):
        call = _parse_json_call(stripped, tool_names)
        if call is not None:
            return [call], ""
    return [], content


class _ToolCallAccumulator:
    """Reassemble streamed ``tool_calls`` deltas, which arrive in fragments by index."""

    def __init__(self) -> None:
        self._parts: dict[int, dict[str, Any]] = {}

    def add(self, deltas: Iterable[dict[str, Any]]) -> None:
        for position, delta in enumerate(deltas):
            index = delta.get("index", position)
            part = self._parts.setdefault(index, {"id": "", "name": "", "arguments": "", "extra": None})
            if delta.get("id"):
                part["id"] = delta["id"]
            if delta.get("extra_content"):
                part["extra"] = delta["extra_content"]
            function = delta.get("function") or {}
            if function.get("name"):
                part["name"] += function["name"]
            if function.get("arguments"):
                args = function["arguments"]
                part["arguments"] += args if isinstance(args, str) else json.dumps(args)

    def calls(self) -> list[ToolCall]:
        return [
            ToolCall(p["id"] or _new_call_id(), p["name"], p["arguments"], p["extra"])
            for _, p in sorted(self._parts.items())
            if p["name"]
        ]


IMAGE_OMITTED = "(image not shown: the current model cannot view images)"
# Gemini's documented placeholder for function calls it did not produce itself (earlier
# turns by another model, after set_model): without a signature Gemini 3 rejects them.
GEMINI_SKIP_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def is_gemini(base_url: str) -> bool:
    """Whether *base_url* is Google's OpenAI-compatible Gemini endpoint."""
    return "generativelanguage.googleapis.com" in base_url or "aiplatform.googleapis.com" in base_url


DEEPSEEK_THINKING_OFF = {"thinking": {"type": "disabled"}}


def is_deepseek(base_url: str) -> bool:
    """Whether *base_url* is DeepSeek's own API (not a reseller such as OpenRouter)."""
    return "api.deepseek.com" in base_url


# Qwen4's template writes every earlier reply as `<think>...</think>` and, unlike Qwen3's, keeps the thinking by
# default (``preserve_thinking``). One sent without it reads as a reply that did not think.
KEEPS_THINKING = re.compile(r"qwen[-_ ]?4(?![\d.])", re.IGNORECASE)


def sends_thinking(model: ModelSpec, provider: Provider) -> bool:
    """Whether earlier replies go back to *model* with the thinking they were written with.

    DeepSeek always, as it requires it; else the model's own ``send_thinking``, and by default Qwen4. Measured on
    Qwen4 35B-A3B: without it 78-97% of an agent's steps did not think at all, though it ran at ``xhigh``; with it 8%.
    """
    if is_deepseek(provider.base_url):
        return True
    return bool(KEEPS_THINKING.search(model.model_id)) if model.send_thinking is None else model.send_thinking


# The longest thinking, in tokens, sent back to a model that does not require it, and the part of the window it may take
# at most (a sub-agent's is far smaller). Measured on a voxel-palace run that kept all of it: three replies thought for
# 19,000 to 32,000 tokens, over half of what filled its first long session in 40 steps. At 4,000, plans that were
# thought out and not yet written down were lost, and thought out again.
MAX_SENT_THINKING = 16_000
SENT_THINKING_SHARE = 16


def _too_long(thinking: str, limit: int) -> bool:
    """Whether *thinking* is over *limit* tokens: about 3 characters a token (measured), 1.15 for Chinese.

    Read from the text alone, so a reply is sent the same way in every request and the prefix stays cached.
    """
    if len(thinking) <= limit:
        return False
    cjk = sum("\u2e80" <= c <= "\u9fff" or "\uff00" <= c <= "\uffef" for c in thinking)
    return cjk / 1.15 + (len(thinking) - cjk) / 3 > limit


def _text_only(content: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """Replace image parts with a note; a content list that is all text becomes one string."""
    parts = [p if p.get("type") != "image_url" else {"type": "text", "text": IMAGE_OMITTED} for p in content]
    if all(p.get("type") == "text" for p in parts):
        return "\n\n".join(p.get("text", "") for p in parts)
    return parts


def adapt_messages(messages: list[dict[str, Any]], vision: bool, gemini: bool,
                   reasoning: bool = False, longest: int = 0) -> list[dict[str, Any]]:
    """Fit a conversation to one model; the stored conversation itself is never changed.

    - Models without vision get a note in place of each image, so a conversation
      that a vision model has seen can continue on a text-only one.
    - Tool calls carry ``extra_content`` only for Gemini, which needs a thought
      signature on the first call of each turn; other servers may reject the field.
    - Assistant messages keep their ``reasoning_content`` only when *reasoning* is set
      (``sends_thinking``: Qwen4, and DeepSeek, which answers 400 to a request with tools
      that leaves it out, and then gets ``""`` for replies written without thinking or by
      another model). Thinking over *longest* tokens is left out (0: none is). Everywhere
      else it is dropped, so the server sees the same prefix as if it were never stored.
    """
    adapted = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and not vision:
            message = {**message, "content": _text_only(content)}
        if message.get("role") == "assistant":
            if reasoning:
                thinking = message.get("reasoning_content") or ""
                message = {**message, "reasoning_content": "" if longest and _too_long(thinking, longest) else thinking}
            elif "reasoning_content" in message:
                message = {k: v for k, v in message.items() if k != "reasoning_content"}
        calls = message.get("tool_calls")
        if calls:
            if gemini:
                if not any(c.get("extra_content") for c in calls):
                    calls = [{**calls[0], "extra_content": GEMINI_SKIP_SIGNATURE}, *calls[1:]]
            else:
                calls = [{k: v for k, v in c.items() if k != "extra_content"} for c in calls]
            message = {**message, "tool_calls": calls}
        adapted.append(message)
    return adapted


def _usage_from(data: dict[str, Any]) -> Usage:
    details = data.get("completion_tokens_details") or {}
    prompt_details = data.get("prompt_tokens_details") or {}
    reported = "cached_tokens" in prompt_details or "prompt_cache_hit_tokens" in data
    return Usage(
        prompt_tokens=int(data.get("prompt_tokens") or 0),
        completion_tokens=int(data.get("completion_tokens") or 0),
        reasoning_tokens=int(details.get("reasoning_tokens") or 0),
        cached_tokens=int(prompt_details.get("cached_tokens") or data.get("prompt_cache_hit_tokens") or 0),
        cached_reported=reported,
    )


def _number(data: dict[str, Any], key: str) -> float:
    try:
        return float(data.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _add_server_stats(usage: Usage, chunk: dict[str, Any]) -> None:
    """What a local server reports beside ``usage``: speculative decoding and its own prefill timing.

    LM Studio sends ``stats`` with the draft counts (its MTP / draft-model decoding); llama.cpp sends
    ``timings`` with the draft counts, the cached and processed prompt tokens, and the prefill time.
    """
    stats = chunk.get("stats")
    if isinstance(stats, dict) and "total_draft_tokens_count" in stats:
        usage.draft_tokens = int(_number(stats, "total_draft_tokens_count"))
        usage.draft_accepted = int(_number(stats, "accepted_draft_tokens_count"))
    timings = chunk.get("timings")
    if isinstance(timings, dict):
        if "draft_n" in timings:
            usage.draft_tokens = int(_number(timings, "draft_n"))
            usage.draft_accepted = int(_number(timings, "draft_n_accepted"))
        if "cache_n" in timings:
            usage.cached_tokens = int(_number(timings, "cache_n"))
            usage.cached_reported = True
        if _number(timings, "prompt_ms") > 0:
            usage.prefill_tokens = int(_number(timings, "prompt_n"))
            usage.prefill_seconds = _number(timings, "prompt_ms") / 1000


def _raise_for_error(status: int, body: str) -> None:
    message = f"HTTP {status}: {body[:500]}"
    if _OVERFLOW.search(body):
        raise ContextOverflowError(message, status=status)
    raise ModelError(message, retryable=status == 429 or status >= 500, status=status)


class OpenAICompatClient:
    """Chat client bound to one model on one provider; *window*: the context its user may fill, if not the model's."""

    def __init__(self, provider: Provider, model: ModelSpec, window: int = 0):
        self.provider = provider
        self.model = model
        self.window = window or model.context_length
        self._http = httpx.Client(timeout=httpx.Timeout(provider.timeout, connect=15.0))

    def close(self) -> None:
        self._http.close()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.provider.headers}
        key = self.provider.resolve_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def build_payload(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        thinking: bool | None,
        max_tokens: int | None,
        effort: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Return the JSON body for a streamed chat-completions request.

        Request params stack: ``extra_params``, then the ``mode_params`` of *mode* (a task's write or chat
        mode), then the effort level. Only parameters change; messages and tools are the same in every mode.
        """
        payload: dict[str, Any] = {
            "model": self.model.model_id,
            "messages": adapt_messages(messages, self.model.vision, is_gemini(self.provider.base_url),
                                       reasoning=sends_thinking(self.model, self.provider),
                                       longest=0 if is_deepseek(self.provider.base_url)
                                       else min(MAX_SENT_THINKING, self.window // SENT_THINKING_SHARE)),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if cap := max_tokens or self.model.max_output_tokens:  # 0: no cap of ours, the service's own applies
            payload["max_tokens"] = cap
        if tools:
            payload["tools"] = tools
        payload.update(self.model.extra_params)
        payload.update(self.model.mode_params.get(mode, {}))
        level = select_effort(self.model, effort, thinking)
        if level == "off":
            # A DeepSeek model added before its preset knew how still gets thinking switched off.
            deepseek = is_deepseek(self.provider.base_url)
            payload.update(self.model.thinking_off or (
                DEEPSEEK_THINKING_OFF if deepseek and self.model.thinking == "toggle" else {}))
        payload.update(effort_levels(self.model)[level])
        return payload

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        thinking: bool | None = None,
        effort: str | None = None,
        mode: str | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaCallback | None = None,
        on_wait: Callable[[], None] | None = None,
        stop_event: threading.Event | None = None,
        guard: ThinkingGuard | None = None,
    ) -> ChatResponse:
        """Send one streamed request and return the assembled response.

        Args:
            messages: OpenAI-format conversation.
            tools: OpenAI-format tool schemas.
            thinking: Whether the model may reason before answering.
            effort: A supported named request preset; takes precedence over the legacy boolean.
            mode: The task's mode, which picks the model's ``mode_params`` (none for other callers).
            max_tokens: Output cap (default: the model's ``max_output_tokens``; neither set: none sent).
            on_delta: Receives ``("reasoning" | "content", text)`` as it streams.
            on_wait: Called if the request must wait for a provider slot.
            stop_event: When set, the request is aborted with ``Cancelled``.
            guard: Watches the thinking as it streams; when it has gone on too long or begun
                repeating itself the reply ends there with ``finish_reason="thinking"`` (closing the
                stream also stops the server generating), and the guard says why. Usage is left
                empty: the server never sent its final chunk.
        """
        payload = self.build_payload(messages, tools, thinking, max_tokens, effort, mode)
        url = self.provider.base_url.rstrip("/") + "/chat/completions"
        with provider_slot(self.provider.name, self.provider.max_concurrency, on_wait):
            start = time.monotonic()
            try:
                with self._http.stream("POST", url, headers=self._headers(), json=payload) as response:
                    if response.status_code >= 400:
                        _raise_for_error(response.status_code, response.read().decode("utf-8", "replace"))
                    result = self._consume(response, start, on_delta, stop_event, guard)
            except httpx.TransportError as e:
                raise ModelError(f"{type(e).__name__}: {e}", retryable=True) from e
        if result.finish_reason in SERVER_ABORTS:
            raise ModelError(f"the server broke off the reply (finish_reason={result.finish_reason})", retryable=True)
        if tools and result.content:
            names = {t["function"]["name"] for t in tools}
            if not result.tool_calls:
                result.tool_calls, result.content = extract_text_tool_calls(result.content, names)
            elif "<tool_call>" in result.content:
                # Some calls came through the API and more were written as text beside them (measured on a
                # local Qwen server); the text ones were dropped without a word. A copy of an API call is not
                # run twice.
                written, content = extract_text_tool_calls(result.content, names)
                made = {_call_key(c) for c in result.tool_calls}
                extra = [c for c in written if _call_key(c) not in made]
                if extra:
                    result.tool_calls = [*result.tool_calls, *extra]
                    result.content = content
        return result

    def _consume(
        self,
        response: httpx.Response,
        start: float,
        on_delta: DeltaCallback | None,
        stop_event: threading.Event | None,
        guard: ThinkingGuard | None = None,
    ) -> ChatResponse:
        result = ChatResponse()
        content: list[str] = []
        reasoning: list[str] = []
        stopped = False  # the guard ended the reply itself
        calls = _ToolCallAccumulator()
        server_stats: list[dict[str, Any]] = []  # applied once usage is known: they may come before it
        for line in response.iter_lines():
            if stop_event is not None and stop_event.is_set():
                raise Cancelled()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                break
            try:
                chunk = json.loads(body)
            except ValueError:
                continue  # a malformed chunk must not kill a task that is otherwise fine
            if not isinstance(chunk, dict):
                continue  # ...nor a stray value where an object was expected
            if chunk.get("error"):
                error = chunk["error"]
                _raise_for_error(500, error.get("message", str(error)) if isinstance(error, dict) else str(error))
            if chunk.get("usage"):
                result.usage = _usage_from(chunk["usage"])
            if chunk.get("stats") or chunk.get("timings"):
                server_stats.append(chunk)
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                think = delta.get("reasoning_content") or delta.get("reasoning")
                text = delta.get("content")
                if (think or text or delta.get("tool_calls")) and result.ttft is None:
                    result.ttft = time.monotonic() - start
                if think:
                    reasoning.append(think)
                    if on_delta:
                        on_delta("reasoning", think)
                    if guard is not None and guard.feed(think):
                        result.finish_reason = "thinking"
                        stopped = True
                        break
                if text:
                    content.append(text)
                    if on_delta:
                        on_delta("content", text)
                if delta.get("tool_calls"):
                    calls.add(delta["tool_calls"])
                if choice.get("finish_reason"):
                    result.finish_reason = choice["finish_reason"]
            if stopped:
                break
        for chunk in server_stats:
            _add_server_stats(result.usage, chunk)
        result.content = "".join(content)
        result.reasoning = "".join(reasoning)
        result.tool_calls = calls.calls()
        result.elapsed = time.monotonic() - start
        return result
