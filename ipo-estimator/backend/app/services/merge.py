"""Deduplicate source records into canonical IPOs and merge field values by
source priority, keeping every source's value as provenance."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..adapters.base import IPO_FIELDS, IpoRecord
from ..models import Board, GmpObservation, Ipo, IpoFieldSource, IpoSourceRef, IpoStatus
from .normalize import normalize_company_name

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
DATE_FIELDS = {"open_date", "close_date", "allotment_date", "listing_date"}
NAME_MATCH_RATIO = 0.93
DATE_MATCH_WINDOW = timedelta(days=45)


def today_ist() -> date:
    return datetime.now(IST).date()


def compute_status(ipo: Ipo, today: date) -> IpoStatus:
    if ipo.status_override is not None:
        return ipo.status_override
    if ipo.listing_date and today >= ipo.listing_date:
        return IpoStatus.LISTED
    if ipo.close_date and today > ipo.close_date:
        return IpoStatus.CLOSED
    if ipo.open_date and today >= ipo.open_date:
        return IpoStatus.OPEN
    return IpoStatus.UPCOMING


def _boards_compatible(a: Board | None, b: Board | None) -> bool:
    return a is None or b is None or a == b


def _dates_compatible(a: date | None, b: date | None) -> bool:
    return a is None or b is None or abs(a - b) <= DATE_MATCH_WINDOW


def find_match(session: Session, rec: IpoRecord) -> Ipo | None:
    ref = session.scalar(
        select(IpoSourceRef).where(IpoSourceRef.source == rec.source, IpoSourceRef.external_id == rec.external_id)
    )
    if ref:
        return ref.ipo
    if rec.isin:
        hit = session.scalar(select(Ipo).where(Ipo.isin == rec.isin))
        if hit:
            return hit
    norm = normalize_company_name(rec.company_name)
    cutoff = (rec.open_date or today_ist()) - timedelta(days=400)
    candidates = session.scalars(
        select(Ipo).where(or_(Ipo.open_date.is_(None), Ipo.open_date >= cutoff))
    ).all()
    best: tuple[float, Ipo] | None = None
    for ipo in candidates:
        if not _boards_compatible(ipo.board, rec.board) or not _dates_compatible(ipo.open_date, rec.open_date):
            continue
        if ipo.isin and rec.isin and ipo.isin != rec.isin:
            continue
        if rec.symbol and ipo.symbol and rec.symbol.upper() == ipo.symbol.upper():
            return ipo
        ratio = 1.0 if ipo.normalized_name == norm else SequenceMatcher(None, ipo.normalized_name, norm).ratio()
        if ratio >= NAME_MATCH_RATIO and (best is None or ratio > best[0]):
            best = (ratio, ipo)
    return best[1] if best else None


def _decode(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field in DATE_FIELDS:
        return date.fromisoformat(value)
    if field == "board":
        return Board(value)
    return value


def recompute_canonical(ipo: Ipo, priority: Callable[[str], int], today: date) -> None:
    by_field: dict[str, list[IpoFieldSource]] = {}
    for fs in ipo.field_sources:
        by_field.setdefault(fs.field, []).append(fs)
    for field in IPO_FIELDS:
        rows = by_field.get(field)
        if not rows:
            if field != "company_name":
                setattr(ipo, field, None)
            continue
        winner = max(rows, key=lambda r: (priority(r.source), r.fetched_at))
        setattr(ipo, field, _decode(field, winner.value))
    ipo.normalized_name = normalize_company_name(ipo.company_name)
    if ipo.field_sources:
        ipo.last_seen_at = max(fs.fetched_at for fs in ipo.field_sources)
    ipo.status = compute_status(ipo, today)


def upsert_record(session: Session, rec: IpoRecord, priority: Callable[[str], int], today: date) -> tuple[Ipo, bool]:
    """Returns (ipo, created)."""
    ipo = find_match(session, rec)
    created = ipo is None
    if ipo is None:
        ipo = Ipo(company_name=rec.company_name, normalized_name=normalize_company_name(rec.company_name))
        session.add(ipo)
        session.flush()

    ref = next((r for r in ipo.source_refs if r.source == rec.source and r.external_id == rec.external_id), None)
    if ref is None:
        ipo.source_refs.append(IpoSourceRef(source=rec.source, external_id=rec.external_id,
                                            first_seen_at=rec.fetched_at, last_seen_at=rec.fetched_at))
    else:
        ref.last_seen_at = rec.fetched_at

    existing = {fs.field: fs for fs in ipo.field_sources if fs.source == rec.source}
    for field, value in rec.field_values().items():
        fs = existing.get(field)
        if fs is None:
            ipo.field_sources.append(IpoFieldSource(field=field, source=rec.source, value=value,
                                                    source_url=rec.source_url, fetched_at=rec.fetched_at))
        else:
            fs.value, fs.source_url, fs.fetched_at = value, rec.source_url, rec.fetched_at
    if rec.reported_status == IpoStatus.WITHDRAWN:
        ipo.status_override = IpoStatus.WITHDRAWN

    recompute_canonical(ipo, priority, today)
    if rec.gmp_rs is not None or rec.gmp_pct is not None:
        record_gmp(session, ipo, rec)
    return ipo, created


def record_gmp(session: Session, ipo: Ipo, rec: IpoRecord) -> GmpObservation | None:
    """Append a GMP observation stamped with the fetch time. Ignored once the
    IPO has listed: a 'GMP' seen on or after listing day is not a pre-listing
    signal and must never reach the training data."""
    seen_on = rec.fetched_at.astimezone(IST).date()
    if ipo.listing_date and seen_on >= ipo.listing_date:
        return None
    existing = session.scalar(select(GmpObservation).where(
        GmpObservation.ipo_id == ipo.id, GmpObservation.observed_at == rec.fetched_at,
        GmpObservation.source == rec.source))
    if existing:
        return existing
    obs = GmpObservation(ipo_id=ipo.id, observed_at=rec.fetched_at, gmp_rs=rec.gmp_rs,
                         gmp_pct=rec.gmp_pct, source=rec.source, source_url=rec.source_url)
    session.add(obs)
    return obs


def field_conflicts(ipo: Ipo) -> dict[str, list[dict[str, Any]]]:
    """Fields where sources disagree, for display."""
    by_field: dict[str, list[IpoFieldSource]] = {}
    for fs in ipo.field_sources:
        by_field.setdefault(fs.field, []).append(fs)
    out = {}
    for field, rows in by_field.items():
        if len({repr(r.value) for r in rows}) > 1:
            out[field] = [{"source": r.source, "value": r.value, "fetched_at": r.fetched_at.isoformat()} for r in rows]
    return out
