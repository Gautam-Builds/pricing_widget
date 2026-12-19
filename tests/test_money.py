from __future__ import annotations

import pytest

from shared.money import (
    MAX_PRICE_PAISE_DEFAULT,
    format_inr,
    format_inr_diff,
    parse_inr_to_paise,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0),
        (".50", 50),
        ("120", 12000),
        ("845.5", 84550),
        ("845.50", 84550),
        ("845.500", 84550),  # Trailing zeros tolerated
        ("₹120.00", 12000),
        ("Rs. 845.25", 84525),
        ("INR 150.75", 15075),
        ("1,250.50", 125050),
        ("₹1,25,450.50", 12545050),
        ("1,00,00,000.00", MAX_PRICE_PAISE_DEFAULT),
    ],
)
def test_parse_valid_inr_prices(raw: str, expected: int) -> None:
    assert parse_inr_to_paise(raw) == expected


@pytest.mark.parametrize(
    ("raw", "error_fragment"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("-10.00", "negative"),
        ("845,50", "comma placement"),  # Prevent silent 100x misparse
        ("1,23,45", "comma placement"),
        ("845.125", "2 decimal places"),
        ("abc", "valid numeric"),
        ("₹100.20.30", "valid numeric"),
        ("10000000.01", "maximum"),
    ],
)
def test_parse_invalid_inr_prices(raw: str, error_fragment: str) -> None:
    with pytest.raises(ValueError, match=error_fragment):
        parse_inr_to_paise(raw)


def test_parse_rejects_non_string_input() -> None:
    with pytest.raises(TypeError, match="as text"):
        parse_inr_to_paise(845.50)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("paise", "include_symbol", "expected"),
    [
        (0, True, "₹0.00"),
        (50, True, "₹0.50"),
        (12000, True, "₹120.00"),
        (125050, False, "1,250.50"),
        (12545025, True, "₹1,25,450.25"),
        (1000000000, True, "₹1,00,00,000.00"),
        (-84550, True, "-₹845.50"),
    ],
)
def test_format_inr(paise: int, include_symbol: bool, expected: str) -> None:
    assert format_inr(paise, include_symbol=include_symbol) == expected


@pytest.mark.parametrize(
    ("diff_paise", "expected"),
    [
        (250, "+₹2.50"),
        (-1000, "-₹10.00"),
        (0, "₹0.00"),
    ],
)
def test_format_inr_diff(diff_paise: int, expected: str) -> None:
    assert format_inr_diff(diff_paise) == expected
