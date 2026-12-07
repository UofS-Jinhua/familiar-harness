import pytest

from duration import parse_duration


@pytest.mark.parametrize("text,seconds", [
    ("90s", 90), ("5m", 300), ("2h", 7200), (" 7m ", 420),
    ("1h30m", 5400), ("2m5s", 125), ("1h30m15s", 5415), ("1h5s", 3605),
])
def test_durations(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "5x", "m5", "1.5h"])
def test_rejects(text):
    with pytest.raises(ValueError):
        parse_duration(text)
