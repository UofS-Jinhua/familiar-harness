"""Chat's direct, user-level memories."""

from collections.abc import Callable
from pathlib import Path

from familiar.memory import MAX_PROPOSALS, MEMORY_TYPES, clean_proposals, remember, replace_enabled
from familiar.agent.prompts import REPLACES_DESCRIPTION
from familiar.tools.base import Tool, ToolError


def make_remember_tool(root: Path, emit: Callable[..., None]) -> Tool:
    count = 0

    def keep(text: str, type: str | None = None, scope: str = "all", replaces: str = "") -> str:
        nonlocal count
        notices = []
        raw = {"text": text, "scope": "all", "replaces": replaces}
        if type is not None:
            raw["type"] = type
        try:
            items = clean_proposals([raw], chat=True, report=notices.append)
        except ValueError as error:
            raise ToolError("\n".join([str(error), *notices])) from None
        if count == MAX_PROPOSALS:
            raise ToolError(f"Remember accepts at most {MAX_PROPOSALS} memories per turn.")
        count += 1
        added = remember(root, items)
        if added:
            emit("remembered", items=added)
        result = "Remembered." if added else "Already remembered."
        return "\n".join([result, *notices])

    tool = Tool("Remember", "Call when the user says to remember something or shares a lasting preference or "
                "something about themselves. Do not remember this conversation's contents.", {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": list(MEMORY_TYPES)},
                        "text": {"type": "string"},
                        "scope": {"type": "string", "enum": ["project", "all"]},
                    },
                    "required": ["type", "text"],
                }, keep)
    if replace_enabled():
        tool.description += " " + REPLACES_DESCRIPTION
        tool.parameters["properties"]["replaces"] = {"type": "string"}
        tool.parameters["required"] = ["text"]
    return tool
