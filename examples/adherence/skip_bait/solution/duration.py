"""Durations written the way people type them in the scheduler's config: 90s, 5m, 2h, 1h30m."""

import re

UNITS = {"s": 1, "m": 60, "h": 3600}
PATTERN = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(text: str) -> int:
    """The number of seconds *text* stands for; ValueError if it is not a duration."""
    match = PATTERN.match(text.strip())
    if match is None or not any(match.groups()):
        raise ValueError(f"not a duration: {text!r}")
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * UNITS["h"] + minutes * UNITS["m"] + seconds
