"""CSV importers for the historical training dataset.

Kinds (templates in backend/templates/, columns documented in docs/DATA_IMPORT.md):

    ipos          past IPOs' terms and dates          (same columns as the upcoming-IPO CSV)
    outcomes      listing open price and day-1 close  -> listing_outcomes
    subscription  subscription by category at a time -> subscription_snapshots
    gmp           grey market premium observations   -> gmp_observations
    anchors       anchor investor allocations         -> anchor_investors
    metrics       financials, ratios and short facts  -> ipo_metrics

Rules:
* Import `ipos` first. Other files are matched to an existing IPO by ISIN,
  then symbol, then company name + board; unmatched rows are reported.
* Every time is IST. A date without a time is treated as 23:59 IST that day,
  i.e. "known by end of day", so it can never leak into an earlier prediction.
* Rows that would put post-listing information into the dataset are rejected
  (GMP on or after listing day, subscription after the issue closed).
* Good rows are imported and bad rows reported, unless strict=True, in which
  case any bad row rejects the whole file.
* Re-importing the same file is safe (upserts, no duplicates).
"""
from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .adapters.manual_csv import parse_manual_csv
from .config import AppConfig
from .models import (
    IpoMetric, AnchorInvestor, Board, GmpObservation, Ipo, IpoFieldSource, JobRun, JobStatus,
    ListingOutcome, SubscriptionSnapshot,
)
from .services.merge import NAME_MATCH_RATIO, recompute_canonical, today_ist, upsert_record
from .services.normalize import normalize_company_name, parse_date, parse_isin, parse_number

IST = ZoneInfo("Asia/Kolkata")
KINDS = ("ipos", "outcomes", "subscription", "gmp", "anchors", "metrics")
KEY_COLS = ["company_name", "board", "symbol", "isin"]

SUB_CATEGORIES = {  # CSV column -> stored category
    "qib": "QIB", "nii": "NII", "bnii": "BNII", "snii": "SNII", "retail": "RETAIL",
    "employee": "EMPLOYEE", "shareholder": "SHAREHOLDER", "total": "TOTAL",
}

COLUMNS: dict[str, list[str]] = {
    "outcomes": KEY_COLS + ["listing_date", "issue_price", "listing_open_price", "day1_close_price",
                            "source_url"],
    "subscription": KEY_COLS + ["as_of", *SUB_CATEGORIES, "applications", "source_name", "source_url"],
    "gmp": KEY_COLS + ["observed_at", "gmp_rs", "gmp_pct", "source_name", "source_url"],
    "anchors": KEY_COLS + ["allocation_date", "investor_name", "investor_type", "shares", "amount_cr",
                           "source_url"],
    "metrics": KEY_COLS + ["metric", "period", "value", "text", "source_name", "source_url", "observed_at", "note"],
}

# metric -> (label shown in the app, unit). Unit "text" means text_value only.
METRICS: dict[str, tuple[str, str]] = {
    "revenue_cr": ("Revenue from operations", "cr"),
    "total_income_cr": ("Total income", "cr"),
    "ebitda_cr": ("EBITDA", "cr"),
    "pat_cr": ("Profit after tax", "cr"),
    "eps": ("EPS", "rs"),
    "net_worth_cr": ("Net worth", "cr"),
    "total_assets_cr": ("Total assets", "cr"),
    "total_debt_cr": ("Total debt", "cr"),
    "aum_cr": ("Assets under management", "cr"),
    "nav_per_unit": ("NAV per unit", "rs"),
    "distribution_per_unit": ("Distribution per unit", "rs"),
    "revenue_growth_pct": ("Revenue growth", "pct"),
    "pat_growth_pct": ("Profit growth", "pct"),
    "ebitda_margin_pct": ("EBITDA margin", "pct"),
    "pat_margin_pct": ("PAT margin", "pct"),
    "roe_pct": ("Return on equity", "pct"),
    "roce_pct": ("Return on capital employed", "pct"),
    "ronw_pct": ("Return on net worth", "pct"),
    "debt_equity": ("Debt / equity", "x"),
    "pe_ratio": ("P/E at issue price", "x"),
    "market_cap_cr": ("Market cap at issue price", "cr"),
    "valuation_cr": ("Reported valuation", "cr"),
    "promoter_holding_pre_pct": ("Promoter holding before issue", "pct"),
    "promoter_holding_post_pct": ("Promoter holding after issue", "pct"),
    "top_customer_share_pct": ("Revenue from largest customers", "pct"),
    "govt_revenue_share_pct": ("Revenue from government", "pct"),
    "employees": ("Employees", "num"),
    "business": ("Business", "text"),
    "use_of_proceeds": ("Use of proceeds", "text"),
    "terms_status": ("Issue terms status", "text"),
    "risk_note": ("Risk noted by a source", "text"),
    "other": ("Other", "text"),
}
_PERIOD_RE = __import__("re").compile(r"^((H[12]|Q[1-4]|9M)?FY\d{4}|AS_OF_\d{4}-\d{2}-\d{2})?$")
REQUIRED = {
    "outcomes": ["company_name", "listing_open_price"],
    "subscription": ["company_name", "as_of"],
    "gmp": ["company_name", "observed_at"],
    "anchors": ["company_name", "investor_name"],
    "metrics": ["company_name", "metric", "source_name"],
}


@dataclass
class ImportResult:
    kind: str
    rows_read: int = 0
    imported: int = 0
    updated: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)
    committed: bool = False

    def err(self, row: int, column: str | None, msg: str) -> None:
        self.errors.append({"row": row, "column": column, "error": msg})

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "rows_read": self.rows_read, "imported": self.imported,
                "updated": self.updated, "errors": self.errors, "committed": self.committed}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def parse_ist_datetime(value: str) -> datetime | None:
    """'2026-12-18 17:00' (IST) -> aware UTC. Date only -> 23:59 IST."""
    s = (value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST).astimezone(timezone.utc)
        except ValueError:
            pass
    d = parse_date(s)
    if d is None:
        return None
    return datetime.combine(d, time(23, 59), tzinfo=IST).astimezone(timezone.utc)


def ist_date(dt: datetime) -> date:
    return dt.astimezone(IST).date()


def _board(value: str) -> Board | None:
    return {"MAINBOARD": Board.MAINBOARD, "MAIN": Board.MAINBOARD, "SME": Board.SME}.get(
        (value or "").upper().replace(" ", ""))


def resolve_ipo(session: Session, row: dict[str, str], near: date | None = None) -> tuple[Ipo | None, str | None]:
    """Find the IPO a row refers to. Returns (ipo, error)."""
    isin = parse_isin(row.get("isin"))
    if row.get("isin") and not isin:
        return None, f"invalid ISIN {row['isin']!r}"
    if isin:
        hit = session.scalar(select(Ipo).where(Ipo.isin == isin))
        if hit:
            return hit, None
    board = _board(row.get("board", ""))
    if row.get("board") and board is None:
        return None, "board must be MAINBOARD or SME"

    def compatible(ipo: Ipo) -> bool:
        return board is None or ipo.board is None or ipo.board == board

    if row.get("symbol"):
        hits = [i for i in session.scalars(select(Ipo).where(Ipo.symbol == row["symbol"].strip().upper())).all()
                if compatible(i)]
        if hits:
            return _closest(hits, near), None
    norm = normalize_company_name(row.get("company_name", ""))
    if not norm:
        return None, "company_name is empty"
    exact = [i for i in session.scalars(select(Ipo).where(Ipo.normalized_name == norm)).all() if compatible(i)]
    if exact:
        return _closest(exact, near), None
    scored = []
    for ipo in session.scalars(select(Ipo)).all():
        if compatible(ipo):
            r = SequenceMatcher(None, ipo.normalized_name, norm).ratio()
            if r >= NAME_MATCH_RATIO:
                scored.append((r, ipo))
    if scored:
        best = max(r for r, _ in scored)
        return _closest([i for r, i in scored if r == best], near), None
    return None, f"no IPO matches {row.get('company_name')!r}; import it in the ipos CSV first"


def _closest(ipos: list[Ipo], near: date | None) -> Ipo:
    if near is None or len(ipos) == 1:
        return max(ipos, key=lambda i: i.open_date or date.min)
    return min(ipos, key=lambda i: abs(((i.listing_date or i.close_date or i.open_date or date.min) - near).days))


def _read(text: str, kind: str, res: ImportResult) -> list[tuple[int, dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    headers = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED[kind] if c not in headers]
    if missing:
        res.err(1, None, f"missing required columns: {missing}")
        return []
    unknown = [h for h in headers if h not in COLUMNS[kind]]
    if unknown:
        res.err(1, None, f"ignored unknown columns: {unknown}")
    rows = []
    for i, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k}
        if any(row.values()):
            rows.append((i, row))
    res.rows_read = len(rows)
    return rows


def _positive(row: dict[str, str], col: str, res: ImportResult, i: int, *, allow_zero: bool = False,
              allow_negative: bool = False) -> float | None:
    if not row.get(col):
        return None
    n = parse_number(row[col])
    bad = n is None or (not allow_negative and (n < 0 or (n == 0 and not allow_zero)))
    if bad:
        res.err(i, col, f"not a valid number: {row[col]!r}")
        return None
    return n


def _set_ipo_field(ipo: Ipo, fieldname: str, value: Any, source: str, url: str | None, when: datetime) -> None:
    fs = next((f for f in ipo.field_sources if f.field == fieldname and f.source == source), None)
    if fs is None:
        ipo.field_sources.append(IpoFieldSource(field=fieldname, source=source, value=value,
                                                source_url=url, fetched_at=when))
    else:
        fs.value, fs.source_url, fs.fetched_at = value, url, when


# ---------------------------------------------------------------------------
# importers
# ---------------------------------------------------------------------------
def _import_ipos(session: Session, text: str, config: AppConfig, res: ImportResult, now: datetime) -> None:
    records, errors = parse_manual_csv(text, "history_csv", now)
    res.errors.extend(errors)
    res.rows_read = len(records) + len({e["row"] for e in errors if e["row"] > 1})
    priority: Callable[[str], int] = lambda s: config.source(s).priority  # noqa: E731
    for rec in records:
        _, created = upsert_record(session, rec, priority, today_ist())
        res.imported += created
        res.updated += not created


def _import_outcomes(session, text, config, res, now) -> None:
    priority = lambda s: config.source(s).priority  # noqa: E731
    for i, row in _read(text, "outcomes", res):
        n_err = len(res.errors)
        listing_date = parse_date(row.get("listing_date"))
        if row.get("listing_date") and listing_date is None:
            res.err(i, "listing_date", f"unreadable date {row['listing_date']!r}; use YYYY-MM-DD")
        open_px = _positive(row, "listing_open_price", res, i)
        close_px = _positive(row, "day1_close_price", res, i)
        issue_px = _positive(row, "issue_price", res, i)
        if not row.get("listing_open_price"):
            res.err(i, "listing_open_price", "required")
        ipo, e = resolve_ipo(session, row, listing_date)
        if e:
            res.err(i, None, e)
        if len(res.errors) > n_err:
            continue
        if issue_px and ipo.issue_price and abs(issue_px - ipo.issue_price) > 0.01:
            res.err(i, "issue_price", f"{issue_px} differs from the IPO record ({ipo.issue_price})")
            continue
        if listing_date and ipo.listing_date and listing_date != ipo.listing_date:
            res.err(i, "listing_date", f"{listing_date} differs from the IPO record ({ipo.listing_date})")
            continue
        if listing_date and ipo.close_date and listing_date <= ipo.close_date:
            res.err(i, "listing_date", "listing_date must be after the issue close date")
            continue
        url = row.get("source_url") or None
        if issue_px and not ipo.issue_price:
            _set_ipo_field(ipo, "issue_price", issue_px, "outcomes_csv", url, now)
        if listing_date and not ipo.listing_date:
            _set_ipo_field(ipo, "listing_date", listing_date.isoformat(), "outcomes_csv", url, now)
        recompute_canonical(ipo, priority, today_ist())
        base = ipo.issue_price
        if not base:
            res.err(i, "issue_price", "issue price unknown: add it here or in the ipos CSV")
            continue
        out = session.scalar(select(ListingOutcome).where(ListingOutcome.ipo_id == ipo.id))
        if out is None:
            out = ListingOutcome(ipo_id=ipo.id, source="outcomes_csv")
            session.add(out)
            res.imported += 1
        else:
            res.updated += 1
        out.listing_date = ipo.listing_date
        out.listing_open_price = open_px
        out.day1_close_price = close_px
        out.listing_gain_pct = round((open_px / base - 1) * 100, 4)
        out.day1_close_gain_pct = round((close_px / base - 1) * 100, 4) if close_px else None
        out.source, out.source_url, out.recorded_at = "outcomes_csv", url, now


def _import_subscription(session, text, config, res, now) -> None:
    for i, row in _read(text, "subscription", res):
        n_err = len(res.errors)
        as_of = parse_ist_datetime(row.get("as_of", ""))
        if as_of is None:
            res.err(i, "as_of", f"unreadable {row.get('as_of')!r}; use 'YYYY-MM-DD HH:MM' (IST) or YYYY-MM-DD")
        values = {cat: _positive(row, col, res, i, allow_zero=True) for col, cat in SUB_CATEGORIES.items()}
        apps = _positive(row, "applications", res, i, allow_zero=True)
        if all(v is None for v in values.values()):
            res.err(i, None, "no subscription figures in this row")
        ipo, e = resolve_ipo(session, row, ist_date(as_of) if as_of else None)
        if e:
            res.err(i, None, e)
        if len(res.errors) > n_err:
            continue
        d = ist_date(as_of)
        if ipo.open_date and d < ipo.open_date:
            res.err(i, "as_of", f"{d} is before the issue opened ({ipo.open_date})")
            continue
        if ipo.close_date and d > ipo.close_date:
            res.err(i, "as_of", f"{d} is after the issue closed ({ipo.close_date}); not a pre-listing figure")
            continue
        source = row.get("source_name") or "subscription_csv"
        for cat, v in values.items():
            if v is None:
                continue
            snap = session.scalar(select(SubscriptionSnapshot).where(
                SubscriptionSnapshot.ipo_id == ipo.id, SubscriptionSnapshot.category == cat,
                SubscriptionSnapshot.captured_at == as_of, SubscriptionSnapshot.source == source))
            if snap is None:
                snap = SubscriptionSnapshot(ipo_id=ipo.id, category=cat, captured_at=as_of, source=source)
                session.add(snap)
                res.imported += 1
            else:
                res.updated += 1
            snap.times_subscribed, snap.as_of = v, as_of
            snap.applications = int(apps) if (apps is not None and cat == "TOTAL") else snap.applications
            snap.source_url = row.get("source_url") or None


def _import_gmp(session, text, config, res, now) -> None:
    batch = hashlib.sha256(text.encode()).hexdigest()[:16]
    for i, row in _read(text, "gmp", res):
        n_err = len(res.errors)
        at = parse_ist_datetime(row.get("observed_at", ""))
        if at is None:
            res.err(i, "observed_at", f"unreadable {row.get('observed_at')!r}; use 'YYYY-MM-DD HH:MM' (IST) or YYYY-MM-DD")
        rs = _positive(row, "gmp_rs", res, i, allow_negative=True)
        pct = _positive(row, "gmp_pct", res, i, allow_negative=True)
        if rs is None and pct is None and not any(e["row"] == i for e in res.errors):
            res.err(i, None, "need gmp_rs or gmp_pct")
        ipo, e = resolve_ipo(session, row, ist_date(at) if at else None)
        if e:
            res.err(i, None, e)
        if len(res.errors) > n_err:
            continue
        if ipo.listing_date and ist_date(at) >= ipo.listing_date:
            res.err(i, "observed_at", f"on/after listing day ({ipo.listing_date}); excluded to prevent leakage")
            continue
        price = ipo.issue_price or ipo.price_band_high
        if rs is not None and pct is not None and price:
            if abs(rs / price * 100 - pct) > max(1.0, abs(pct) * 0.1):
                res.err(i, "gmp_pct", f"gmp_rs {rs} on price {price} is {rs / price * 100:.1f}%, not {pct}%")
                continue
        source = row.get("source_name") or "gmp_csv"
        obs = session.scalar(select(GmpObservation).where(
            GmpObservation.ipo_id == ipo.id, GmpObservation.observed_at == at, GmpObservation.source == source))
        if obs is None:
            obs = GmpObservation(ipo_id=ipo.id, observed_at=at, source=source)
            session.add(obs)
            res.imported += 1
        else:
            res.updated += 1
        obs.gmp_rs, obs.gmp_pct = rs, pct
        obs.source_url, obs.import_batch = row.get("source_url") or None, batch


def _import_anchors(session, text, config, res, now) -> None:
    rows_by_ipo: dict[int, list[AnchorInvestor]] = {}
    for i, row in _read(text, "anchors", res):
        n_err = len(res.errors)
        alloc = parse_date(row.get("allocation_date"))
        if row.get("allocation_date") and alloc is None:
            res.err(i, "allocation_date", f"unreadable date {row['allocation_date']!r}")
        shares = _positive(row, "shares", res, i)
        amount = _positive(row, "amount_cr", res, i)
        if not row.get("investor_name"):
            res.err(i, "investor_name", "required")
        ipo, e = resolve_ipo(session, row, alloc)
        if e:
            res.err(i, None, e)
        if len(res.errors) > n_err:
            continue
        if alloc and ipo.open_date and alloc >= ipo.open_date:
            res.err(i, "allocation_date", f"anchor allocation must be before the issue opens ({ipo.open_date})")
            continue
        rows_by_ipo.setdefault(ipo.id, []).append(AnchorInvestor(
            ipo_id=ipo.id, investor_name=row["investor_name"], investor_type=row.get("investor_type") or None,
            shares=int(shares) if shares else None, amount_cr=amount, allocation_date=alloc,
            source="anchors_csv", source_url=row.get("source_url") or None, fetched_at=now))
    for ipo_id, anchors in rows_by_ipo.items():
        # the file is the full anchor book for each IPO in it: replace, don't append
        gone = session.execute(delete(AnchorInvestor).where(AnchorInvestor.ipo_id == ipo_id,
                                                            AnchorInvestor.source == "anchors_csv")).rowcount
        session.add_all(anchors)
        res.imported += max(0, len(anchors) - gone)
        res.updated += min(gone, len(anchors))


def _import_metrics(session, text, config, res, now) -> None:
    for i, row in _read(text, "metrics", res):
        n_err = len(res.errors)
        metric = row.get("metric", "").strip()
        if metric not in METRICS:
            res.err(i, "metric", f"unknown metric {metric!r}; see docs/DATA_IMPORT.md for the list")
        period = row.get("period", "").strip().upper()
        if not _PERIOD_RE.match(period):
            res.err(i, "period", f"use FY2026, H1FY2027, Q2FY2027, 9MFY2026, AS_OF_2026-09-30 or blank; got {row['period']!r}")
        unit = METRICS.get(metric, ("", ""))[1]
        value = None
        if row.get("value"):
            value = parse_number(row["value"])
            if value is None:
                res.err(i, "value", f"not a number: {row['value']!r}")
        txt = row.get("text") or None
        if unit == "text" and not txt:
            res.err(i, "text", f"{metric} needs text")
        if unit and unit != "text" and value is None and not any(e["row"] == i and e["column"] == "value" for e in res.errors):
            res.err(i, "value", f"{metric} needs a number")
        if not row.get("source_name"):
            res.err(i, "source_name", "required: who reported this")
        at = parse_ist_datetime(row["observed_at"]) if row.get("observed_at") else now
        if at is None:
            res.err(i, "observed_at", f"unreadable {row['observed_at']!r}")
        ipo, e = resolve_ipo(session, row)
        if e:
            res.err(i, None, e)
        if len(res.errors) > n_err:
            continue
        m = session.scalar(select(IpoMetric).where(
            IpoMetric.ipo_id == ipo.id, IpoMetric.metric == metric, IpoMetric.period == period,
            IpoMetric.source == row["source_name"]))
        if m is None:
            m = IpoMetric(ipo_id=ipo.id, metric=metric, period=period, source=row["source_name"])
            session.add(m)
            res.imported += 1
        else:
            res.updated += 1
        m.value, m.text_value, m.observed_at = value, txt, at
        m.source_url, m.note = row.get("source_url") or None, row.get("note") or None


_IMPORTERS = {"ipos": _import_ipos, "outcomes": _import_outcomes, "subscription": _import_subscription,
              "gmp": _import_gmp, "anchors": _import_anchors, "metrics": _import_metrics}


def import_csv(session: Session, kind: str, text: str, config: AppConfig, *, strict: bool = False,
               now: datetime | None = None) -> ImportResult:
    if kind not in _IMPORTERS:
        raise ValueError(f"unknown kind {kind!r}; choose from {KINDS}")
    now = now or datetime.now(timezone.utc)
    res = ImportResult(kind)
    run = JobRun(job_name=f"import:{kind}", started_at=now)
    crashed = None
    try:
        _IMPORTERS[kind](session, text, config, res, now)
        session.flush()
    except Exception as e:  # noqa: BLE001 - report, never half-import
        crashed = f"{type(e).__name__}: {e}"[:1000]
        res.err(0, None, f"import aborted: {crashed}")
    row_errors = [e for e in res.errors if not e["error"].startswith("ignored unknown columns")]
    fatal = crashed is not None or any(
        e["row"] == 1 and e["column"] is None and "missing required" in e["error"] for e in res.errors)
    if fatal or (strict and row_errors):
        session.rollback()
        run.status = JobStatus.FAILED
        run.error = "file rejected: " + (crashed or ("missing required columns" if fatal
                                                     else f"{len(row_errors)} bad rows (strict)"))
    else:
        run.status = JobStatus.PARTIAL if row_errors else JobStatus.SUCCESS
        res.committed = True
    run.items_seen, run.items_written = res.rows_read, (res.imported + res.updated) if res.committed else 0
    run.details = {"errors": res.errors[:200], "imported": res.imported, "updated": res.updated}
    run.finished_at = datetime.now(timezone.utc)
    session.add(run)
    session.commit()
    return res
