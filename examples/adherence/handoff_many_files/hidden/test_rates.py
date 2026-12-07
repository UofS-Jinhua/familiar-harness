from money import convert
from rates import TABLE


def test_huf():
    assert TABLE["HUF"] == 365.0
    assert round(convert(1, "USD", "HUF"), 6) == 365.0


def test_others_untouched():
    assert TABLE["JPY"] == 151.0 and TABLE["THB"] == 36.4
