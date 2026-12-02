"""Arithmetic, statistics and parsing helpers."""
from __future__ import annotations

import re

_NUMBER = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")


def add(a, b):
    return a + b


def subtract(a, b):
    return a - b


def divide(a, b):
    if b == 0:
        raise ValueError("division by zero")
    return a / b


def mean(xs):
    xs = list(xs)
    if not xs:
        raise ValueError("mean of an empty list")
    return sum(xs) / len(xs)


def median(xs):
    xs = sorted(xs)
    if not xs:
        raise ValueError("median of an empty list")
    n = len(xs)
    mid = n // 2
    if n % 2 == 1:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2


def parse_number(s):
    """Accept '1,234.5', '-3', ' 42 '; reject anything else with ValueError."""
    text = str(s).strip()
    if not _NUMBER.match(text):
        raise ValueError(f"not a number: {s!r}")
    return float(text.replace(",", ""))


def percent_change(old, new):
    if old == 0:
        raise ValueError("percent change from zero is undefined")
    return (new - old) / old * 100
