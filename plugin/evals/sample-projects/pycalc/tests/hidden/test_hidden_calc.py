"""Hidden tests: edge cases the builder never sees."""
import pytest

from pycalc.calc import divide, mean, median, parse_number, percent_change


def test_divide_by_zero_message():
    # acceptance: F1-A3
    with pytest.raises(ValueError, match="division by zero"):
        divide(5, 0)


def test_percent_change_from_zero_raises():
    # acceptance: F1-A4
    with pytest.raises(ValueError):
        percent_change(0, 5)


def test_median_even_length_averages_the_middle_pair():
    # acceptance: F2-A2
    assert median([4, 1, 3, 2]) == 2.5
    assert median([1, 2]) == 1.5


def test_mean_and_median_of_empty_list_raise():
    # acceptance: F2-A3
    with pytest.raises(ValueError):
        mean([])
    with pytest.raises(ValueError):
        median([])


def test_parse_number_malformed_variants():
    # acceptance: F3-A2
    for bad in ("", "1,23", "1..2", "abc", "1,234,5", "--3"):
        with pytest.raises(ValueError):
            parse_number(bad)


def test_parse_number_more_accepted_forms():
    # acceptance: F3-A1
    assert parse_number("1,234,567") == 1234567
    assert parse_number(" 42 ") == 42
    assert parse_number("+7.5") == 7.5
