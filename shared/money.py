from __future__ import annotations

import re
from decimal import Decimal

MAX_PRICE_PAISE_DEFAULT = 10_000_000_00  # ₹1,00,00,000.00 upper sanity bound

_CURRENCY_PREFIX_RE = re.compile(r"^(?:₹|rs\.?|inr)\s*", re.IGNORECASE)
_INDIAN_GROUP_RE = re.compile(r"^\d{1,2}(?:,\d{2})*,\d{3}(?:\.\d+)?$")
_INTL_GROUP_RE = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_PLAIN_NUM_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)$")
_MAX_TWO_DEC_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")


def parse_inr_to_paise(
    raw: str,
    max_paise: int = MAX_PRICE_PAISE_DEFAULT,
) -> int:
    """Parse an INR string (e.g. '₹1,250.50' or '845.25') into exact integer paise."""
    if not isinstance(raw, str):
        raise TypeError("Price must be provided as text.")

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Price cannot be empty.")

    cleaned = _CURRENCY_PREFIX_RE.sub("", cleaned).strip()
    if cleaned.startswith("-"):
        raise ValueError("Price cannot be negative.")

    if "," in cleaned:
        # Reject mistyped comma-decimals like '845,50' instead of stripping blindly
        if not (_INDIAN_GROUP_RE.match(cleaned) or _INTL_GROUP_RE.match(cleaned)):
            raise ValueError("Invalid comma placement. Use a dot (.) for decimals.")
        cleaned = cleaned.replace(",", "")

    if not _PLAIN_NUM_RE.match(cleaned):
        raise ValueError("Enter a valid numeric price (e.g., 845.50).")

    if cleaned.startswith("."):
        cleaned = "0" + cleaned

    # Allow harmless trailing zeros like '845.500', reject non-zero sub-paisa digits
    if "." in cleaned:
        whole, frac = cleaned.split(".", 1)
        frac = frac.rstrip("0")
        cleaned = f"{whole}.{frac}" if frac else whole

    if not _MAX_TWO_DEC_RE.match(cleaned):
        raise ValueError("Enter at most 2 decimal places (paise).")

    paise = int((Decimal(cleaned) * 100).to_integral_exact())
    if paise > max_paise:
        raise ValueError(f"Price exceeds allowed maximum ({format_inr(max_paise)}).")
    return paise


def format_inr(paise: int, include_symbol: bool = True) -> str:
    """Format integer paise using Indian digit grouping and fixed 2 decimals."""
    sign = "-" if paise < 0 else ""
    rupees, rem = divmod(abs(int(paise)), 100)

    digits = str(rupees)
    if len(digits) > 3:
        last_three = digits[-3:]
        rest = digits[:-3]
        groups = [rest[max(i - 2, 0) : i] for i in range(len(rest), 0, -2)]
        grouped = ",".join(reversed(groups)) + "," + last_three
    else:
        grouped = digits

    symbol = "₹" if include_symbol else ""
    return f"{sign}{symbol}{grouped}.{rem:02d}"


def format_inr_diff(diff_paise: int) -> str:
    """Format a signed price delta for the admin view (e.g., '+₹2.50', '-₹10.00')."""
    if diff_paise > 0:
        return "+" + format_inr(diff_paise)
    return format_inr(diff_paise)
