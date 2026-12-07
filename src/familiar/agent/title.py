"""A short title for a new chat, written by a helper model after its first task.

The chat is created with the first line of the request as its title; this replaces it with what the
chat is about. It runs once per chat, off the task's thread, and keeps the old title on any failure.
"""

import logging

from familiar.models import make_client
from familiar.models.registry import Registry, RegistryError, effective_thinking, select_effort
from familiar.models.types import Cancelled, ModelError

logger = logging.getLogger(__name__)

PROMPT = """\
Give this conversation a title for a list of chats: at most 6 words, in the language the user wrote in, \
naming what the user wanted. No quotes, no trailing period, nothing else.

The user's request:
{task}

The assistant's answer (possibly truncated):
{answer}"""

MAX_TITLE = 80


def clean_title(text: str) -> str:
    """The first non-empty line, without quotes, markdown or a trailing period; "" when nothing is left."""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    line = line.removeprefix("Title:").removeprefix("title:").strip().strip("#*`").rstrip("。.").strip()
    while len(line) >= 2 and line[0] in "\"'“「《" and line[-1] in "\"'”」》":
        line = line[1:-1].strip()
    line = line.rstrip("。.").strip()
    return line if len(line) <= MAX_TITLE else line[: MAX_TITLE - 1] + "…"


def write_title(registry: Registry, task: str, answer: str, task_model: str | None = None) -> str:
    """Ask the ``title`` role (unset: it follows a local task's model, as other helpers do) for a title.

    Returns "" when there is no model for it or the model fails; thinking is off, a title needs none.
    """
    try:
        model, _ = registry.helper("title", task_model)
        resolved = registry.resolve("title", model)
        resolved.thinking = effective_thinking(resolved.model, False)
    except RegistryError:
        return ""
    client = make_client(resolved)
    try:
        response = client.chat(
            [{"role": "user", "content": PROMPT.format(task=task.strip()[:2000], answer=answer.strip()[:1500])}],
            # A model that always thinks spends its budget there first.
            thinking=resolved.thinking, max_tokens=2048 if resolved.thinking else 60,
            effort=select_effort(resolved.model, thinking=False),
        )
        return clean_title(response.content)
    except (ModelError, Cancelled) as e:
        logger.info("chat title generation failed: %s", e)
        return ""
    finally:
        client.close()
