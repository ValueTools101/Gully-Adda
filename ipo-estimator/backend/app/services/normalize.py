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


def parse_date_near(value: object, ref: date) -> date | None:
    """Like parse_date, but also reads dates without a year ('22-Dec', 'Dec 22')
    by choosing the year that puts the date closest to `ref`."""
    d = parse_date(value)
    if d is not None or value is None:
        return d
    s = re.sub(r"\s+", " ", str(value).strip().rstrip(","))
    for fmt in ("%d-%b", "%d %b", "%b %d", "%d-%B", "%d %B", "%B %d"):
        try:
            md = datetime.strptime(f"2000 {s}", f"%Y {fmt}")
        except ValueError:
            continue
        cands = []
        for y in (ref.year - 1, ref.year, ref.year + 1):
            try:
                cands.append(date(y, md.month, md.day))
            except ValueError:
                pass
        return min(cands, key=lambda c: abs((c - ref).days)) if cands else None
    return None


def parse_gmp(value: object) -> tuple[float | None, float | None]:
    """'₹45 (12.50%)' -> (45.0, 12.5); '45' -> (45.0, None); '--' -> (None, None).
    Negative premiums ('-12', '₹-12') are kept."""
    if value is None:
        return None, None
    s = str(value).replace(",", "").strip()
    pct_m = re.search(r"(-?\d+(?:\.\d+)?)\s*%", s)
    pct = float(pct_m.group(1)) if pct_m else None
    rest = s[: pct_m.start()] if pct_m else s
    rs_m = re.search(r"(-?\d+(?:\.\d+)?)", rest.replace("₹", " ").replace("Rs.", " "))
    rs = float(rs_m.group(1)) if rs_m else None
    return rs, pct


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
