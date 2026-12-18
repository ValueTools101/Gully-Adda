"""Manual CSV of upcoming IPOs that you maintain yourself.

Always legal, highest priority by default, and the fallback whenever an
automated source is disabled or broken. Template: templates/manual_upcoming_ipos.csv
"""
from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..models import Board, IpoStatus
from ..services.normalize import (
    normalize_company_name, parse_date, parse_isin, parse_number, split_list,
)
from .base import IpoListingAdapter, IpoRecord, register

COLUMNS = [
    "company_name", "board", "exchanges", "symbol", "isin", "sector",
    "price_band_low", "price_band_high", "issue_price", "issue_size_cr",
    "fresh_issue_cr", "ofs_cr", "lot_size", "open_date", "close_date",
    "allotment_date", "listing_date", "lead_managers", "registrar",
    "status", "source_url",
]
REQUIRED = ["company_name", "board"]
DATE_COLS = ["open_date", "close_date", "allotment_date", "listing_date"]
NUM_COLS = ["price_band_low", "price_band_high", "issue_price", "issue_size_cr",
            "fresh_issue_cr", "ofs_cr"]


class RowError(dict):
    """{'row': int, 'column': str|None, 'error': str}"""


def parse_manual_csv(text: str, source: str, fetched_at: datetime) -> tuple[list[IpoRecord], list[RowError]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    headers = [h.strip() for h in (reader.fieldnames or [])]
    errors: list[RowError] = []
    missing = [c for c in REQUIRED if c not in headers]
    if missing:
        return [], [RowError(row=1, column=None, error=f"missing required columns: {missing}")]
    unknown = [h for h in headers if h not in COLUMNS]
    if unknown:
        errors.append(RowError(row=1, column=None, error=f"ignored unknown columns: {unknown}"))

    records: list[IpoRecord] = []
    for i, raw in enumerate(reader, start=2):  # row 1 is the header
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        row_errs: list[RowError] = []

        def err(col: str | None, msg: str) -> None:
            row_errs.append(RowError(row=i, column=col, error=msg))

        name = row.get("company_name", "")
        if not name:
            err("company_name", "required")
        board_s = row.get("board", "").upper().replace(" ", "")
        board = {"MAINBOARD": Board.MAINBOARD, "MAIN": Board.MAINBOARD, "SME": Board.SME}.get(board_s)
        if board is None:
            err("board", "must be MAINBOARD or SME")

        vals: dict[str, Any] = {}
        for c in DATE_COLS:
            if row.get(c):
                d = parse_date(row[c])
                if d is None:
                    err(c, f"unreadable date {row[c]!r}; use YYYY-MM-DD")
                vals[c] = d
        for c in NUM_COLS:
            if row.get(c):
                n = parse_number(row[c])
                zero_ok = c in ("fresh_issue_cr", "ofs_cr")   # a fresh-only issue has OFS 0
                if n is None or n < 0 or (n == 0 and not zero_ok):
                    err(c, f"must be a positive number, got {row[c]!r}")
                vals[c] = n
        if row.get("lot_size"):
            n = parse_number(row["lot_size"])
            if n is None or n <= 0 or n != int(n):
                err("lot_size", f"must be a positive whole number, got {row['lot_size']!r}")
            else:
                vals["lot_size"] = int(n)
        if row.get("isin"):
            vals["isin"] = parse_isin(row["isin"])
            if vals["isin"] is None:
                err("isin", f"not a valid Indian ISIN: {row['isin']!r}")

        lo, hi = vals.get("price_band_low"), vals.get("price_band_high")
        if lo and hi and lo > hi:
            err("price_band_low", "price_band_low is above price_band_high")
        o, c_, a, l_ = (vals.get(k) for k in DATE_COLS)
        if o and c_ and c_ < o:
            err("close_date", "close_date before open_date")
        if c_ and a and a < c_:
            err("allotment_date", "allotment_date before close_date")
        if c_ and l_ and l_ <= c_:
            err("listing_date", "listing_date must be after close_date")
        f, s_, t = vals.get("fresh_issue_cr"), vals.get("ofs_cr"), vals.get("issue_size_cr")
        if f is not None and s_ is not None and t is not None and abs(f + s_ - t) > max(0.02 * t, 0.5):
            err("issue_size_cr", f"fresh ({f}) + OFS ({s_}) does not add up to issue size ({t})")

        status = None
        if row.get("status"):
            st = row["status"].upper()
            if st != "WITHDRAWN":
                err("status", "only WITHDRAWN may be set manually; other statuses are computed from dates")
            else:
                status = IpoStatus.WITHDRAWN

        if row_errs:
            errors.extend(row_errs)
            continue
        ext = row.get("isin") or row.get("symbol") or normalize_company_name(name)
        try:
            records.append(IpoRecord(
                source=source,
                external_id=hashlib.sha1(f"{board_s}:{ext}".encode()).hexdigest()[:16],
                source_url=row.get("source_url") or None,
                fetched_at=fetched_at,
                company_name=name,
                board=board,
                exchanges=split_list(row.get("exchanges")),
                symbol=row.get("symbol") or None,
                sector=row.get("sector") or None,
                lead_managers=split_list(row.get("lead_managers")),
                registrar=row.get("registrar") or None,
                reported_status=status,
                raw=row,
                **vals,
            ))
        except ValidationError as e:
            errors.append(RowError(row=i, column=None, error=str(e)))
    return records, errors


@register
class ManualCsvAdapter(IpoListingAdapter):
    name = "manual_csv"
    terms_note = "Data you enter yourself."

    def __init__(self, cfg, http, name=None) -> None:
        super().__init__(cfg, http, name)
        self.last_errors: list[RowError] = []

    def fetch_raw(self) -> str:
        p = Path(self.cfg.options.get("path", "./data/manual_upcoming_ipos.csv"))
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def parse(self, raw: str, fetched_at: datetime) -> list[IpoRecord]:
        if not raw.strip():
            self.last_errors = []
            return []
        records, self.last_errors = parse_manual_csv(raw, self.name, fetched_at)
        return records
