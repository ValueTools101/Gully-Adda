"""NSE public IPO lists (current and upcoming issues).

Status: DISABLED by default. NSE's website terms of use govern automated
access; review them and decide before setting `sources.nse.enabled: true`.
The adapter honours robots.txt, rate limits and caches regardless.

IMPORTANT: this sandbox could not reach nseindia.com, so the response shape in
tests/fixtures/nse_*.json is reconstructed from NSE's public JSON as I know it
and must be checked against a live response before relying on it. The parser
is defensive: unknown or missing keys become None (missing), never guesses.
NSE's `issueSize` is a share count, not rupees, so it is NOT mapped to
issue_size_cr; it is kept in the raw payload only.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from ..models import Board, IpoStatus
from ..services.normalize import normalize_company_name, parse_date, parse_number, parse_price_band
from .base import IpoListingAdapter, IpoRecord, register

BASE = "https://www.nseindia.com"
ENDPOINTS = {
    "current": f"{BASE}/api/ipo-current-issue",
    "upcoming": f"{BASE}/api/all-upcoming-issues?category=ipo",
}
_SME_SERIES = {"SME", "SM", "ST"}


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, "", "-"):
            return d[k]
    return None


@register
class NseIpoAdapter(IpoListingAdapter):
    name = "nse"
    terms_note = "nseindia.com public pages. Check NSE website terms before enabling."

    def fetch_raw(self) -> dict[str, Any]:
        assert self.http is not None
        host = "www.nseindia.com"
        if self.cfg.min_interval_seconds:
            self.http.set_min_interval(host, self.cfg.min_interval_seconds)
        # NSE's JSON endpoints expect the session cookies set by the home page.
        self.http.get(BASE + "/", cache_ttl=0)
        out: dict[str, Any] = {}
        for key, url in ENDPOINTS.items():
            res = self.http.get(url, cache_ttl=self.cfg.cache_ttl_seconds,
                                headers={"Accept": "application/json", "Referer": BASE + "/market-data/all-upcoming-issues-ipo"})
            out[key] = {"url": url, "data": res.json()}
        return out

    def parse(self, raw: dict[str, Any], fetched_at: datetime) -> list[IpoRecord]:
        records: dict[str, IpoRecord] = {}
        for key in ("upcoming", "current"):   # current overrides upcoming for the same issue
            block = raw.get(key) or {}
            rows = block.get("data") or []
            if isinstance(rows, dict):        # some NSE endpoints wrap the list
                rows = rows.get("data") or []
            for row in rows:
                rec = self._parse_row(row, block.get("url"), fetched_at)
                if rec is not None:
                    records[rec.external_id] = rec
        return list(records.values())

    def _parse_row(self, row: dict[str, Any], url: str | None, fetched_at: datetime) -> IpoRecord | None:
        name = _first(row, "companyName", "company_name", "name")
        if not name:
            return None
        symbol = _first(row, "symbol")
        series = str(_first(row, "series") or "").upper()
        board = Board.SME if series in _SME_SERIES else Board.MAINBOARD if series == "EQ" else None
        lo, hi = parse_price_band(_first(row, "priceBand", "issuePrice", "price_band"))
        lot = parse_number(_first(row, "lotSize", "minBidQuantity", "marketLot"))
        status = str(_first(row, "status") or "").lower()
        ext_key = symbol or normalize_company_name(str(name))
        return IpoRecord(
            source=self.name,
            external_id=hashlib.sha1(f"{series}:{ext_key}".encode()).hexdigest()[:16],
            source_url=url,
            fetched_at=fetched_at,
            company_name=str(name).strip(),
            board=board,
            exchanges=["NSE"],
            symbol=str(symbol).strip() if symbol else None,
            price_band_low=lo,
            price_band_high=hi,
            lot_size=int(lot) if lot and lot == int(lot) else None,
            open_date=parse_date(_first(row, "issueStartDate", "openDate")),
            close_date=parse_date(_first(row, "issueEndDate", "closeDate")),
            reported_status=IpoStatus.WITHDRAWN if "withdraw" in status else None,
            raw=row,
        )
