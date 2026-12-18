"""IPO discovery job: run every enabled listing adapter, merge results.

One failing source never stops the others; each source gets its own JobRun row
so /health and the app can show exactly which data is stale."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..adapters.base import IpoListingAdapter, enabled_adapters
from ..adapters.http import PoliteHttpClient
from ..config import AppConfig
from ..models import Ipo, JobRun, JobStatus
from .merge import compute_status, today_ist, upsert_record

log = logging.getLogger(__name__)
JOB_NAME = "ipo_discovery"


def run_discovery(
    session: Session,
    config: AppConfig,
    http: PoliteHttpClient | None = None,
    adapters: list[IpoListingAdapter] | None = None,
    now: datetime | None = None,
    today: date | None = None,
) -> JobRun:
    now = now or datetime.now(timezone.utc)
    today = today or today_ist()
    if adapters is None:
        adapters = enabled_adapters(config, "ipo_listing", http)  # type: ignore[assignment]
    priority = lambda src: config.source(src).priority  # noqa: E731

    parent = JobRun(job_name=JOB_NAME, started_at=now, details={"sources": {}})
    session.add(parent)
    session.commit()

    failures = 0
    summary: dict[str, str] = {}   # kept outside the session: per-source rollbacks must not erase it
    for adapter in adapters:
        run = JobRun(job_name=JOB_NAME, source=adapter.name, started_at=datetime.now(timezone.utc))
        session.add(run)
        try:
            records = adapter.fetch(now)
            created = 0
            for rec in records:
                _, is_new = upsert_record(session, rec, priority, today)
                created += is_new
            run.items_seen = len(records)
            run.items_written = len(records)
            row_errors = getattr(adapter, "last_errors", [])
            run.details = {"created": created, "row_errors": list(row_errors)[:200]}
            run.status = JobStatus.PARTIAL if row_errors else JobStatus.SUCCESS
            session.commit()
        except Exception as e:  # noqa: BLE001 - isolate each source
            session.rollback()  # nothing from a failed source is half-written
            failures += 1
            log.exception("source %s failed", adapter.name)
            run = JobRun(job_name=JOB_NAME, source=adapter.name, started_at=run.started_at,
                         status=JobStatus.FAILED)
            run.error = f"{type(e).__name__}: {e}"[:2000]
        run.finished_at = datetime.now(timezone.utc)
        session.add(run)
        session.commit()
        summary[adapter.name] = run.status.value

    # Dates move on even when no source reports anything new.
    for ipo in session.scalars(select(Ipo)).all():
        ipo.status = compute_status(ipo, today)

    parent.details = {"sources": summary}
    parent.items_seen = len(adapters)
    parent.finished_at = datetime.now(timezone.utc)
    if not adapters:
        parent.status = JobStatus.FAILED
        parent.error = "no ipo_listing sources enabled"
    elif failures == len(adapters):
        parent.status = JobStatus.FAILED
    elif failures:
        parent.status = JobStatus.PARTIAL
    else:
        parent.status = JobStatus.SUCCESS
    session.commit()
    return parent
