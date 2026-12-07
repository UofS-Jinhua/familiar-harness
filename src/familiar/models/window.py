"""Budgets that grow with the context window.

The per-step numbers in the registry (output cap, thinking bound) and the agent's own (handoff notes,
how much of them the next session reads, a local sub-agent's window) were tuned on windows of up to
about 100K tokens. A model loaded with a larger window has room for more of each, and its window is
read from the server at every resolve (``sync.refreshed``, ``auto``), so the bigger numbers follow the
window instead of being written into ``models.yaml``, where they would go stale when LM Studio
reloads the model with another context length.

Up to ``REFERENCE_CONTEXT`` the numbers are used as they are; above it they grow in proportion to the
window, up to ``MAX_SCALE`` times (a 1M cloud window must not turn 3,000-token notes into 30,000).
"""

REFERENCE_CONTEXT = 100_000
MAX_SCALE = 4.0
_ROUND = 256  # scaled numbers are kept to whole blocks, so the settings page shows round figures


def window_scale(context: int) -> float:
    """How much larger than the registry's numbers a window of *context* tokens allows: 1.0 up to 100K."""
    return min(MAX_SCALE, max(1.0, context / REFERENCE_CONTEXT))


def scaled(value: int, context: int) -> int:
    """*value* grown in proportion to the window; 0 (no bound) stays 0."""
    factor = window_scale(context)
    if value <= 0 or factor == 1.0:
        return value
    return max(value, round(value * factor / _ROUND) * _ROUND)
