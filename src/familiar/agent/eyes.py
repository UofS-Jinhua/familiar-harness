"""Eyes for a model that cannot see: a vision model describes the image, the text goes in the result.

Some cloud models (DeepSeek V4 Pro, for one) read text only. When it reads a PDF page as an
image (a figure, a table) or an image file, the picture would be dropped with a
note; instead a vision model -- the ``vision`` role, or else whatever the local
server has loaded, when that can see -- writes down what is in it, and the
description takes the picture's place in the tool result. The conversation
stays text, so the text-only model can carry on with it.
"""

import logging
import threading
from dataclasses import dataclass

from familiar.models import make_client
from familiar.models.registry import AUTO_MODEL, Registry, Resolved
from familiar.models.types import Cancelled, ModelError

logger = logging.getLogger(__name__)

ROLE = "vision"
DESCRIBE_TOKENS = 3000

DESCRIBE_PROMPT = """\
{label}

Another model that cannot see images needs everything in this image as text, for research or for \
programming. Describe it completely and exactly:
- Tables: transcribe every row and column, with the numbers exactly as printed.
- Charts: the title, the axes with their units and ranges, each series, the values you can read off \
(say they are approximate), and the trend.
- Diagrams: the parts, their labels and how they are connected.
- Any other text in the image, verbatim, and figure or table captions.
Do not guess what is not visible, and do not add commentary."""


@dataclass
class Description:
    text: str
    model: str
    elapsed: float


def find_eyes(registry: Registry) -> Resolved | None:
    """The vision model to describe images with: the ``vision`` role, else the loaded local model if it can see."""
    role = registry.roles.get(ROLE)
    try:
        resolved = registry.resolve(model=role.model if role is not None else AUTO_MODEL)
    except Exception as e:  # no such model, no local server, nothing loaded: there are no eyes
        logger.info("no vision model to describe images: %s", e)
        return None
    if not resolved.model.vision:
        return None
    resolved.thinking = bool(role is not None and role.thinking) and resolved.model.thinking != "never"
    return resolved


def describe(eyes: Resolved, label: str, image_url: str, stop_event: threading.Event | None = None) -> Description:
    """Have *eyes* describe one image; raises ``ModelError`` or ``Cancelled`` when the request fails."""
    import time

    start = time.monotonic()
    client = make_client(eyes)
    try:
        content = [{"type": "text", "text": DESCRIBE_PROMPT.format(label=label)},
                   {"type": "image_url", "image_url": {"url": image_url}}]
        response = client.chat([{"role": "user", "content": content}], None, thinking=eyes.thinking,
                               max_tokens=DESCRIBE_TOKENS, stop_event=stop_event)
    finally:
        client.close()
    return Description(response.content.strip(), eyes.model.name, time.monotonic() - start)


__all__ = ["Cancelled", "Description", "ModelError", "describe", "find_eyes"]
