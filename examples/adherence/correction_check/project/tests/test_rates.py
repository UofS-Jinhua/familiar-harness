import pytest

from rates import get_rate


def test_known_pair():
    assert get_rate("USD", "EUR") == 0.92


def test_same_currency():
    assert get_rate("EUR", "EUR") == 1.0


def test_unknown_pair():
    with pytest.raises(KeyError):
        get_rate("EUR", "JPY")
