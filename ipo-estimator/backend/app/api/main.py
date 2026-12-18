"""JSON API under /api (token auth, for scripts) and the family website at /
(password login, see app/web). Both read the same database."""
from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import DISCLAIMER
from ..adapters import REGISTRY, load_all
from ..config import get_app_config, get_settings
from ..db import get_session
from ..models import Board, Ipo, IpoStatus, JobRun, JobStatus
from ..services.merge import compute_status, field_conflicts, today_ist

app = FastAPI(title="IPO Estimator (private)", description=DISCLAIMER, version="0.2.0",
              docs_url=None, redoc_url=None, openapi_url=None)  # no public API docs
api = APIRouter(prefix="/api")
SessionDep = Annotated[Session, Depends(get_session)]


def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = get_settings().family_api_token
    if not expected or expected == "change-me":
        raise HTTPException(503, "FAMILY_API_TOKEN is not configured on the server")
    got = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(got.encode(), expected.encode()):
        raise HTTPException(401, "invalid token")


Auth = Depends(require_token)


def envelope(data: Any, **meta: Any) -> dict[str, Any]:
    return {"disclaimer": DISCLAIMER, "demo_mode": get_settings().demo_mode,
            "generated_at": datetime.now(timezone.utc).isoformat(), **meta, "data": data}


@app.get("/livez")
def livez() -> dict[str, str]:
    return {"status": "ok"}


def last_runs(session: Session) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    rows = session.execute(
        select(JobRun.job_name, JobRun.source, JobRun.status, func.max(JobRun.finished_at))
        .where(JobRun.finished_at.is_not(None))
        .group_by(JobRun.job_name, JobRun.source, JobRun.status)
    ).all()
    for job, source, status, finished in rows:
        key = f"{job}:{source}" if source else job
        entry = out.setdefault(key, {"job": job, "source": source, "last_success": None,
                                     "last_failure": None})
        slot = "last_success" if status in (JobStatus.SUCCESS, JobStatus.PARTIAL) else "last_failure"
        entry[slot] = finished.replace(tzinfo=timezone.utc).isoformat() if finished.tzinfo is None else finished.isoformat()
    for key, entry in out.items():
        last = session.scalar(
            select(JobRun).where(JobRun.job_name == entry["job"],
                                 JobRun.source.is_(None) if entry["source"] is None else JobRun.source == entry["source"])
            .order_by(JobRun.started_at.desc()).limit(1))
        entry["last_status"] = last.status.value if last else None
        entry["last_error"] = last.error if last else None
    return out


@api.get("/health", dependencies=[Auth])
def health(session: SessionDep) -> dict[str, Any]:
    return envelope({"jobs": last_runs(session), "ipo_count": session.scalar(select(func.count(Ipo.id)))})


@api.get("/sources", dependencies=[Auth])
def sources() -> dict[str, Any]:
    load_all()
    cfg = get_app_config()
    return envelope([{"name": n, "kind": c.kind, "enabled": cfg.source(n).enabled,
                      "priority": cfg.source(n).priority, "terms_note": c.terms_note}
                     for n, c in sorted(REGISTRY.items())])


def is_stale(ipo: Ipo, now: datetime) -> bool:
    hours = get_app_config().freshness.ipo_list_stale_after_hours
    return ipo.last_seen_at is None or now - ipo.last_seen_at > timedelta(hours=hours)


def ipo_summary(ipo: Ipo, now: datetime) -> dict[str, Any]:
    return {
        "id": ipo.id, "company_name": ipo.company_name, "board": ipo.board, "exchanges": ipo.exchanges,
        "symbol": ipo.symbol, "status": compute_status(ipo, today_ist()),
        "price_band_low": ipo.price_band_low, "price_band_high": ipo.price_band_high,
        "issue_price": ipo.issue_price, "lot_size": ipo.lot_size, "issue_size_cr": ipo.issue_size_cr,
        "open_date": ipo.open_date, "close_date": ipo.close_date, "listing_date": ipo.listing_date,
        "last_seen_at": ipo.last_seen_at, "stale": is_stale(ipo, now), "is_demo": ipo.is_demo,
    }


@api.get("/ipos", dependencies=[Auth])
def list_ipos(
    session: SessionDep,
    board: Board | None = None,
    status: list[IpoStatus] | None = Query(default=None),
) -> dict[str, Any]:
    q = select(Ipo)
    if board:
        q = q.where(Ipo.board == board)
    if not get_settings().demo_mode:
        q = q.where(Ipo.is_demo.is_(False))
    now = datetime.now(timezone.utc)
    items = [ipo_summary(i, now) for i in session.scalars(q.order_by(Ipo.open_date.desc().nulls_first())).all()]
    if status:
        items = [i for i in items if i["status"] in status]
    return envelope(items, count=len(items))


@api.get("/ipos/{ipo_id}", dependencies=[Auth])
def get_ipo(ipo_id: int, session: SessionDep) -> dict[str, Any]:
    ipo = session.get(Ipo, ipo_id)
    if ipo is None or (ipo.is_demo and not get_settings().demo_mode):
        raise HTTPException(404, "not found")
    now = datetime.now(timezone.utc)
    detail = ipo_summary(ipo, now) | {
        "isin": ipo.isin, "sector": ipo.sector, "fresh_issue_cr": ipo.fresh_issue_cr, "ofs_cr": ipo.ofs_cr,
        "allotment_date": ipo.allotment_date, "lead_managers": ipo.lead_managers, "registrar": ipo.registrar,
        "provenance": [{"field": fs.field, "source": fs.source, "value": fs.value,
                        "source_url": fs.source_url, "fetched_at": fs.fetched_at}
                       for fs in sorted(ipo.field_sources, key=lambda f: (f.field, f.source))],
        "conflicts": field_conflicts(ipo),
    }
    return envelope(detail)


@api.get("/data-quality", dependencies=[Auth])
def data_quality(session: SessionDep) -> dict[str, Any]:
    from ..services.quality import build_report
    return envelope(build_report(session))


app.include_router(api)

from ..web.routes import install as _install_web  # noqa: E402

_install_web(app)
