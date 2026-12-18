"""Parsing helpers. All return None for anything they cannot read with
confidence: a missing value is better than a wrong one."""
from __future__ import annotations

import re
from datetime import date, datetime

_SUFFIXES = {"limited", "ltd", "pvt", "private", "the", "inc", "corp", "corporation", "ipo", "sme"}
_ISIN_RE = re.compile(r"^IN[A-Z0-9]{9}[0-9]$")


def normalize_company_name(name: str) -> str:
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    tokens = [t for t in s.split() if t not in _SUFFIXES]
    return " ".join(tokens)


def parse_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s or s.lower() in {"-", "na", "n/a", "to be announced", "tba", "null"}:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_number(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "")
    s = re.sub(r"^(rs\.?|inr|₹)\s*", "", s, flags=re.I)
    if not s or s in {"-", "NA", "N/A"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_price_band(value: object) -> tuple[float | None, float | None]:
    """'Rs.100 to Rs.105' / '100-105' / '₹ 100 - 105' / '105' -> (low, high)."""
    if value is None:
        return None, None
    s = str(value).replace(",", "")
    nums = re.findall(r"\d+(?:\.\d+)?", s)
    if len(nums) == 1:
        v = float(nums[0])
        return v, v
    if len(nums) == 2:
        lo, hi = sorted(float(n) for n in nums)
        return lo, hi
    return None, None


def parse_isin(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip().upper()
    return s if _ISIN_RE.match(s) else None


def split_list(value: object, sep: str = ";") -> list[str] | None:
    if value is None:
        return None
    items = [x.strip() for x in str(value).split(sep) if x.strip()]
    return items or None
