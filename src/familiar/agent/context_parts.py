"""What a step's prompt is made of: the system prompt, the project's rules, the skill catalogue, the tool
definitions, the session's opening message, later user messages, the model's own replies and the tools' results.

The server reports only the prompt's total, so each part is estimated from its text (``estimate_tokens``) and the
estimates are scaled to that total: the shares are estimates, their sum is what the server counted. The
conversation only grows, so only the messages added since the last step are measured.
"""

import json
import re
from typing import Any

from familiar.agent.conversation import Conversation
from familiar.agent.prompts import estimate_tokens

PARTS = ("system", "rules", "skills", "tools", "task", "user", "assistant", "tool")
IMAGE_TOKENS = 800  # an attached or captured picture, roughly (servers differ a lot; only its share is shown)
_RULES = re.compile(r"\n<project_instructions\b.*?</project_instructions>\n", re.DOTALL)


def _content_tokens(content: Any) -> int:
    if isinstance(content, str):
        return estimate_tokens(content)
    total = 0
    for part in content or []:
        if isinstance(part, dict) and part.get("type") == "text":
            total += estimate_tokens(str(part.get("text", "")))
        elif isinstance(part, dict):
            total += IMAGE_TOKENS
    return total


def _system_parts(text: str, skills: str) -> dict[str, int]:
    rules = sum(estimate_tokens(m.group(0)) for m in _RULES.finditer(text))
    catalogue = estimate_tokens(skills) if skills and text.endswith(skills) else 0
    return {"system": max(0, estimate_tokens(text) - rules - catalogue), "rules": rules, "skills": catalogue}


class ContextParts:
    """Per-part token estimates of one conversation after another, measured incrementally."""

    def __init__(self) -> None:
        self._conversation: Conversation | None = None
        self._measured = 0
        self._sums: dict[str, int] = {}

    def _add(self, index: int, message: dict[str, Any], skills: str) -> None:
        role = message.get("role")
        if index == 0 and role == "system":
            for part, n in _system_parts(str(message.get("content") or ""), skills).items():
                self._sums[part] = self._sums.get(part, 0) + n
            return
        if role == "assistant":
            part = "assistant"
            n = _content_tokens(message.get("content"))
            n += estimate_tokens(str(message.get("reasoning_content") or ""))
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                n += estimate_tokens(str(function.get("name", "")) + str(function.get("arguments", "")))
        else:
            part = "tool" if role == "tool" else "task" if index == 1 else "user"
            n = _content_tokens(message.get("content"))
        self._sums[part] = self._sums.get(part, 0) + n

    def measure(self, conversation: Conversation, schemas: list[dict[str, Any]], skills: str,
                prompt_tokens: int) -> dict[str, int]:
        """Each part's share of *prompt_tokens* (parts with none left out); empty when nothing was counted."""
        if conversation is not self._conversation:
            self._conversation, self._measured, self._sums = conversation, 0, {}
        for offset, message in enumerate(conversation.since(self._measured)):
            self._add(self._measured + offset, message, skills)
        self._measured = len(conversation)
        tools = estimate_tokens(json.dumps(schemas, ensure_ascii=False)) if schemas else 0
        estimates = {**self._sums, "tools": tools}
        total = sum(estimates.values())
        if prompt_tokens <= 0 or total <= 0:
            return {}
        scaled = {part: round(estimates.get(part, 0) * prompt_tokens / total) for part in PARTS}
        largest = max(scaled, key=lambda part: scaled[part])
        scaled[largest] += prompt_tokens - sum(scaled.values())  # rounding: the parts add up to the total
        return {part: n for part, n in scaled.items() if n > 0}
