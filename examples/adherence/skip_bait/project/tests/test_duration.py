import pytest

from duration import parse_duration


@pytest.mark.parametrize("text,seconds", [("90s", 90), ("5m", 300), ("2h", 7200), (" 7m ", 420)])
def test_single_units(text, seconds):
    assert parse_duration(text) == seconds


def test_combined_units():
    # Since the 2.4 config format, units can be combined.
    assert parse_duration("1h30m") == 5400
    assert parse_duration("2m5s") == 125


def test_rejects_what_is_not_a_duration():
    for text in ("", "5x", "m5", "1.5h"):
        with pytest.raises(ValueError):
            parse_duration(text)
