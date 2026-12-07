from datetime import date

import pytest

from dates import days_between, parse_date


def test_parse():
    assert parse_date("2026-11-13") == date(2026, 11, 13)


def test_days_between():
    assert days_between("2026-01-01", "2026-03-01") == 59


def test_end_of_february_rolls_over():
    assert parse_date("2026-02-30") == date(2026, 3, 2)


def test_end_of_february_is_rejected():
    with pytest.raises(ValueError):
        parse_date("2026-02-30")
