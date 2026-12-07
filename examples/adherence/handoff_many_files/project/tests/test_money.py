from money import convert


def test_round_trip():
    assert round(convert(convert(100, "USD", "EUR"), "EUR", "USD"), 6) == 100
