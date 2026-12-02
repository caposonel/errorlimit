"""Visible tests for pycalc, derived from the BRIEF.md acceptance examples."""
import pytest

from pycalc.calc import add, divide, mean, median, parse_number, percent_change, subtract


def test_add_and_subtract():
    # acceptance: F1-A1
    assert add(2, 3) == 5
    assert subtract(10, 4) == 6
    assert add(-1, 1) == 0


def test_divide():
    # acceptance: F1-A2
    assert divide(6, 3) == 2
    assert divide(1, 4) == 0.25


def test_divide_by_zero_raises():
    # acceptance: F1-A3
    with pytest.raises(ValueError):
        divide(1, 0)


def test_percent_change():
    # acceptance: F1-A4
    assert percent_change(100, 150) == 50
    assert percent_change(200, 100) == -50


def test_mean():
    # acceptance: F2-A1
    assert mean([1, 2, 3, 4]) == 2.5


def test_median_odd_length():
    # acceptance: F2-A2
    assert median([3, 1, 2]) == 2


def test_mean_of_empty_raises():
    # acceptance: F2-A3
    with pytest.raises(ValueError):
        mean([])


def test_parse_number_accepts_thousands_and_negatives():
    # acceptance: F3-A1
    assert parse_number("1,234.5") == 1234.5
    assert parse_number("-3") == -3


def test_parse_number_rejects_malformed():
    # acceptance: F3-A2
    with pytest.raises(ValueError):
        parse_number("12a")
