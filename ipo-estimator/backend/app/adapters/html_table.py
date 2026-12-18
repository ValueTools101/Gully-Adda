"""Generic adapter for IPO lists published as HTML tables (BSE public-issue
pages, aggregator sites). One class, configured per site in config.yaml:

    sources:
      bse:
        adapter: html_table
        enabled: true
        options:
          url: https://...
          exchanges: [BSE]          # optional default
          board: null               # MAINBOARD / SME / null = detect per row

Columns are found by header text (see HEADER_RULES), not by CSS position, so
small layout changes don't break it. If no table on the page has a company
column plus at least one date or price column, the run FAILS loudly (the source
shows as failed in /health) instead of returning wrong numbers. Pages that
build their table with JavaScript will fail this way too.

Only unambiguous units are mapped: issue size only when the header says
crore, GMP only from a header containing "GMP". Everything else stays missing.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from ..models import Board, IpoStatus
from ..services.normalize import (
    normalize_company_name, parse_date_near, parse_gmp, parse_number, parse_price_band,
)
from .base import IpoListingAdapter, IpoRecord, register

IST = ZoneInfo("Asia/Kolkata")


class LayoutChanged(RuntimeError):
    pass


# --------------------------------------------------------------------------
# minimal table extraction (stdlib only)
# --------------------------------------------------------------------------
class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._skip = 0  # inside <script>/<style>

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None and self._stack:
            if self._row:
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._cell is not None and not self._skip:
            self._cell.append(data)


def extract_tables(html: str) -> list[list[list[str]]]:
    p = _TableParser()
    p.feed(html)
    p.close()
    return p.tables


# --------------------------------------------------------------------------
# header matching
# --------------------------------------------------------------------------
# field -> (any of these substrings, none of these substrings). First rule wins
# per column; each field is taken by at most one column.
HEADER_RULES: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("gmp", ("gmp",), ("updated", "last")),
    ("listing_date", ("listing date", "listing on", "listing"), ("gain", "%", "price", "est", "gmp", "listing at", "exchange")),
    ("allotment_date", ("allot", "basis of allot", "boa"), ()),
    ("open_date", ("open", "start date", "issue start", "opening"), ("price",)),
    ("close_date", ("close", "end date", "issue end", "closing"), ("price",)),
    ("price_band", ("price band", "issue price", "price range", "price (", "price"), ("listing", "gmp", "est")),
    ("issue_size_cr", ("size",), ("lot",)),
    ("lot_size", ("lot size", "market lot", "lot", "min. qty", "bid lot"), ()),
    ("board", ("board", "type", "segment", "exchange", "listing at"), ()),
    ("company_name", ("company", "issuer", "ipo name", "issue name", "security name", "name", "ipo"), ("date", "gmp")),
]


def map_headers(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(header):
        h = raw.lower()
        for field, any_of, none_of in HEADER_RULES:
            if field in mapping:
                continue
            if any(a in h for a in any_of) and not any(n in h for n in none_of):
                if field == "issue_size_cr" and not re.search(r"\bcr|crore", h):
                    break  # size in shares or unknown units: leave missing
                mapping[field] = idx
                break
    return mapping


def _usable(mapping: dict[str, int]) -> bool:
    return "company_name" in mapping and bool(
        {"open_date", "close_date", "price_band", "gmp", "listing_date"} & mapping.keys())


_BOARD_NOISE = re.compile(r"\((?:[^)]*\b(?:sme|nse|bse|mainboard|mainline)\b[^)]*)\)", re.I)


def _detect_board(*texts: str) -> Board | None:
    t = " ".join(texts).lower()
    if "sme" in t or "emerge" in t:
        return Board.SME
    if "mainboard" in t or "main board" in t or "mainline" in t:
        return Board.MAINBOARD
    return None


def _detect_exchanges(*texts: str) -> list[str] | None:
    t = " ".join(texts).upper()
    ex = [e for e in ("NSE", "BSE") if re.search(rf"\b{e}\b", t)]
    return ex or None


def _clean_name(cell: str) -> str:
    s = _BOARD_NOISE.sub(" ", cell)
    s = re.sub(r"\bIPO\b.*$", "", s, flags=re.I) if re.search(r"\bIPO\b", s, re.I) else s
    return re.sub(r"\s+", " ", s).strip(" -|")


@register
class HtmlTableAdapter(IpoListingAdapter):
    name = "html_table"
    terms_note = "Public HTML table. robots.txt is enforced; check the site's terms."

    def fetch_raw(self) -> dict[str, Any]:
        url = self.cfg.options.get("url")
        if not url:
            raise LayoutChanged(f"source {self.name}: options.url is not set in config.yaml")
        assert self.http is not None
        if self.cfg.min_interval_seconds:
            from urllib.parse import urlsplit
            self.http.set_min_interval(urlsplit(url).netloc, self.cfg.min_interval_seconds)
        res = self.http.get(url, cache_ttl=self.cfg.cache_ttl_seconds)
        return {"url": url, "html": res.text}

    def parse(self, raw: dict[str, Any], fetched_at: datetime) -> list[IpoRecord]:
        url, html = raw["url"], raw["html"]
        ref = fetched_at.astimezone(IST).date()
        default_board = self.cfg.options.get("board")
        default_ex = self.cfg.options.get("exchanges")
        out: dict[str, IpoRecord] = {}
        usable_tables = 0
        for table in extract_tables(html):
            # the header is the first row that maps to a usable set of columns
            for h_idx, header in enumerate(table[:3]):
                mapping = map_headers(header)
                if _usable(mapping):
                    break
            else:
                continue
            usable_tables += 1
            for row in table[h_idx + 1:]:
                rec = self._row(row, mapping, url, fetched_at, ref, default_board, default_ex)
                if rec is not None:
                    out.setdefault(rec.external_id, rec)
        if usable_tables == 0:
            raise LayoutChanged(
                f"source {self.name}: no table with a company column and a date/price/GMP column at {url} "
                "(layout changed, or the table is built by JavaScript)")
        return list(out.values())

    def _row(self, row, mapping, url, fetched_at, ref, default_board, default_ex) -> IpoRecord | None:
        def cell(field: str) -> str | None:
            i = mapping.get(field)
            if i is None or i >= len(row):
                return None
            v = row[i].strip()
            return v if v and v not in {"-", "--", "NA", "N/A"} else None

        raw_name = cell("company_name")
        if not raw_name:
            return None
        name = _clean_name(raw_name)
        if not name or len(name) < 3:
            return None
        board_cell = cell("board") or ""
        board = Board(default_board) if default_board else _detect_board(raw_name, board_cell)
        lo, hi = parse_price_band(cell("price_band"))
        lot = parse_number(cell("lot_size"))
        gmp_rs, gmp_pct = parse_gmp(cell("gmp"))
        status = IpoStatus.WITHDRAWN if "withdraw" in " ".join(row).lower() else None
        norm = normalize_company_name(name)
        return IpoRecord(
            source=self.name,
            external_id=hashlib.sha1(f"{board.value if board else ''}:{norm}".encode()).hexdigest()[:16],
            source_url=url,
            fetched_at=fetched_at,
            company_name=name,
            board=board,
            exchanges=default_ex or _detect_exchanges(raw_name, board_cell),
            price_band_low=lo,
            price_band_high=hi,
            issue_size_cr=parse_number(cell("issue_size_cr")),
            lot_size=int(lot) if lot and lot == int(lot) else None,
            open_date=parse_date_near(cell("open_date"), ref),
            close_date=parse_date_near(cell("close_date"), ref),
            allotment_date=parse_date_near(cell("allotment_date"), ref),
            listing_date=parse_date_near(cell("listing_date"), ref),
            reported_status=status,
            gmp_rs=gmp_rs,
            gmp_pct=gmp_pct,
            raw={"row": row},
        )
