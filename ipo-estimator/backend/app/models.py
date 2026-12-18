"""Database schema.

Design rules that the rest of the project relies on:

* Every observed number carries a source, a source URL (where one exists) and an
  observation timestamp, so it can be traced and so that feature builders can
  filter strictly on "known at or before time T" (leakage control, Phase 5).
* Time series (subscription, GMP) are append-only snapshots, never overwritten.
* Missing values are stored as NULL, never as 0 or a guess.

Phase 1 creates the core tables plus the snapshot tables whose shape determines
the training dataset. Financials, news, market context, predictions and the
model registry arrive with their phases as additive Alembic migrations.
"""
from __future__ import annotations

import enum
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores aware datetimes as UTC; always returns aware UTC (SQLite drops tz)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime not allowed; use timezone-aware UTC")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Board(str, enum.Enum):
    MAINBOARD = "MAINBOARD"
    SME = "SME"


class IpoStatus(str, enum.Enum):
    UPCOMING = "UPCOMING"        # open date in the future (or dates not announced yet)
    OPEN = "OPEN"
    CLOSED = "CLOSED"            # closed, not yet listed
    LISTED = "LISTED"
    WITHDRAWN = "WITHDRAWN"      # set explicitly by a source or by you


class Ipo(Base):
    """Canonical (merged) view of one IPO. Values are chosen from
    IpoFieldSource rows by source priority; see services/merge.py."""

    __tablename__ = "ipos"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), index=True)
    board: Mapped[Board | None] = mapped_column(Enum(Board, native_enum=False))
    exchanges: Mapped[list[str] | None] = mapped_column(JSON)          # ["NSE", "BSE"]
    symbol: Mapped[str | None] = mapped_column(String(40), index=True)
    isin: Mapped[str | None] = mapped_column(String(12), index=True)
    sector: Mapped[str | None] = mapped_column(String(200))

    price_band_low: Mapped[float | None] = mapped_column(Float)       # Rs per share
    price_band_high: Mapped[float | None] = mapped_column(Float)
    issue_price: Mapped[float | None] = mapped_column(Float)          # final, after book building
    issue_size_cr: Mapped[float | None] = mapped_column(Float)        # Rs crore at upper band
    fresh_issue_cr: Mapped[float | None] = mapped_column(Float)
    ofs_cr: Mapped[float | None] = mapped_column(Float)
    lot_size: Mapped[int | None] = mapped_column(Integer)             # shares per lot

    open_date: Mapped[date | None] = mapped_column(Date, index=True)
    close_date: Mapped[date | None] = mapped_column(Date)
    allotment_date: Mapped[date | None] = mapped_column(Date)
    listing_date: Mapped[date | None] = mapped_column(Date)

    lead_managers: Mapped[list[str] | None] = mapped_column(JSON)
    registrar: Mapped[str | None] = mapped_column(String(200))

    status: Mapped[IpoStatus] = mapped_column(
        Enum(IpoStatus, native_enum=False), default=IpoStatus.UPCOMING, index=True
    )
    status_override: Mapped[IpoStatus | None] = mapped_column(Enum(IpoStatus, native_enum=False))

    is_demo: Mapped[bool] = mapped_column(default=False)   # only ever true under DEMO_MODE
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # last time any source reported it

    field_sources: Mapped[list[IpoFieldSource]] = relationship(
        back_populates="ipo", cascade="all, delete-orphan"
    )
    source_refs: Mapped[list[IpoSourceRef]] = relationship(
        back_populates="ipo", cascade="all, delete-orphan"
    )


class IpoSourceRef(Base):
    """Maps a source's own identifier to our IPO (stable dedup across runs)."""

    __tablename__ = "ipo_source_refs"
    __table_args__ = (UniqueConstraint("source", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(200))
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    ipo: Mapped[Ipo] = relationship(back_populates="source_refs")


class IpoFieldSource(Base):
    """Latest value of one field as reported by one source (provenance).

    The canonical Ipo value is derived from these rows, so every number shown
    in the app can be traced to a source, URL and timestamp, and disagreements
    between sources stay visible."""

    __tablename__ = "ipo_field_sources"
    __table_args__ = (UniqueConstraint("ipo_id", "field", "source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"), index=True)
    field: Mapped[str] = mapped_column(String(60))
    source: Mapped[str] = mapped_column(String(50))
    value: Mapped[Any] = mapped_column(JSON)          # JSON-encoded (dates as ISO strings)
    source_url: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime)

    ipo: Mapped[Ipo] = relationship(back_populates="field_sources")


class AnchorInvestor(Base):
    __tablename__ = "anchor_investors"

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"), index=True)
    investor_name: Mapped[str] = mapped_column(String(300))
    investor_type: Mapped[str | None] = mapped_column(String(60))   # MF, FPI, insurer, AIF, ...
    shares: Mapped[int | None] = mapped_column(Integer)
    amount_cr: Mapped[float | None] = mapped_column(Float)
    allocation_date: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(50))
    source_url: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SubscriptionSnapshot(Base):
    """One category's subscription at one moment. Long format so new categories
    (sNII, bNII, shareholder, ...) need no migration. Append-only."""

    __tablename__ = "subscription_snapshots"
    __table_args__ = (
        UniqueConstraint("ipo_id", "category", "captured_at", "source"),
        Index("ix_sub_ipo_time", "ipo_id", "captured_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(String(30))   # QIB, NII, SNII, BNII, RETAIL, EMPLOYEE, SHAREHOLDER, TOTAL
    times_subscribed: Mapped[float | None] = mapped_column(Float)
    shares_offered: Mapped[int | None] = mapped_column(Integer)
    shares_bid: Mapped[int | None] = mapped_column(Integer)
    applications: Mapped[int | None] = mapped_column(Integer)
    as_of: Mapped[datetime | None] = mapped_column(UTCDateTime)      # time the source says the figure is for
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime)       # when we fetched it
    source: Mapped[str] = mapped_column(String(50))
    source_url: Mapped[str | None] = mapped_column(Text)


class GmpObservation(Base):
    """Grey market premium as reported by a source you are allowed to use, or
    imported from your own CSV. Unofficial and noisy: used as a feature and a
    comparison, never as ground truth."""

    __tablename__ = "gmp_observations"
    __table_args__ = (
        UniqueConstraint("ipo_id", "observed_at", "source"),
        Index("ix_gmp_ipo_time", "ipo_id", "observed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"))
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    gmp_rs: Mapped[float | None] = mapped_column(Float)
    gmp_pct: Mapped[float | None] = mapped_column(Float)   # of issue price (or upper band if not final)
    source: Mapped[str] = mapped_column(String(50))
    source_url: Mapped[str | None] = mapped_column(Text)
    import_batch: Mapped[str | None] = mapped_column(String(64))


class ListingOutcome(Base):
    """The target. Never used as a feature."""

    __tablename__ = "listing_outcomes"

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"), unique=True)
    listing_date: Mapped[date | None] = mapped_column(Date)
    listing_open_price: Mapped[float | None] = mapped_column(Float)
    day1_close_price: Mapped[float | None] = mapped_column(Float)
    listing_gain_pct: Mapped[float | None] = mapped_column(Float)
    day1_close_gain_pct: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(50))
    source_url: Mapped[str | None] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class JobStatus(str, enum.Enum):
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"     # some sources failed
    FAILED = "FAILED"


class JobRun(Base):
    """One run of a job, per source where applicable. Drives /health and
    staleness flags in the app."""

    __tablename__ = "job_runs"
    __table_args__ = (Index("ix_jobrun_name_time", "job_name", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_name: Mapped[str] = mapped_column(String(80))
    source: Mapped[str | None] = mapped_column(String(50))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[JobStatus] = mapped_column(Enum(JobStatus, native_enum=False), default=JobStatus.RUNNING)
    items_seen: Mapped[int] = mapped_column(default=0)
    items_written: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict | None] = mapped_column(JSON)


class IpoMetric(Base):
    """One fact about an IPO as one source states it: a financial figure for a
    period (revenue_cr FY2026), a ratio (roe_pct), or a short text fact
    (business, terms_status). Several sources can report the same metric and
    period; all are kept, and disagreements are shown, never averaged.
    Filled from CSV now, from RHP extraction in Phase 3."""

    __tablename__ = "ipo_metrics"
    __table_args__ = (
        UniqueConstraint("ipo_id", "metric", "period", "source"),
        Index("ix_metric_ipo", "ipo_id", "metric"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"))
    metric: Mapped[str] = mapped_column(String(60))        # see importers.METRICS
    period: Mapped[str] = mapped_column(String(20), default="")   # FY2026, H1FY2027, '' for point-in-time
    value: Mapped[float | None] = mapped_column(Float)
    text_value: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(80))
    source_url: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime)  # when it was collected (leakage control)
    note: Mapped[str | None] = mapped_column(Text)


class ModelRun(Base):
    """One training run: its walk-forward backtest metrics and whether it is the active model."""

    __tablename__ = "model_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(40), unique=True)
    trained_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    n_train: Mapped[int] = mapped_column(Integer)
    chosen: Mapped[str] = mapped_column(String(40))           # which candidate is used for estimates
    metrics_json: Mapped[str] = mapped_column(Text)           # per-candidate backtest metrics
    params_json: Mapped[str] = mapped_column(Text)            # fitted coefficients, residual quantiles
    beats_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str | None] = mapped_column(Text)


class Estimate(Base):
    """Every estimate ever made, so its history can be charted. Never overwritten."""

    __tablename__ = "estimates"
    __table_args__ = (Index("ix_est_ipo_time", "ipo_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ipo_id: Mapped[int] = mapped_column(ForeignKey("ipos.id", ondelete="CASCADE"))
    model_run_id: Mapped[int | None] = mapped_column(ForeignKey("model_runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    stage: Mapped[str] = mapped_column(String(30))            # PRE_OPEN, DURING_BIDDING, AFTER_CLOSE
    gain_pct: Mapped[float | None] = mapped_column(Float)     # point estimate of listing gain %
    low_pct: Mapped[float | None] = mapped_column(Float)
    high_pct: Mapped[float | None] = mapped_column(Float)
    gmp_rs: Mapped[float | None] = mapped_column(Float)       # the same estimate as a premium in rupees
    confidence: Mapped[str] = mapped_column(String(10))       # LOW, MEDIUM, HIGH
    inputs_json: Mapped[str] = mapped_column(Text)            # the exact inputs used, with their timestamps
    drivers_json: Mapped[str] = mapped_column(Text)           # plain-language contributions
    note: Mapped[str | None] = mapped_column(Text)
