"""Durations written the way people type them in the scheduler's config: 90s, 5m, 2h."""

import re

UNITS = {"s": 1, "m": 60, "h": 3600}
PATTERN = re.compile(r"^(\d+)([smh])$")


def parse_duration(text: str) -> int:
    """The number of seconds *text* stands for; ValueError if it is not a duration."""
    match = PATTERN.match(text.strip())
    if match is None:
        raise ValueError(f"not a duration: {text!r}")
    return int(match[1]) * UNITS[match[2]]
