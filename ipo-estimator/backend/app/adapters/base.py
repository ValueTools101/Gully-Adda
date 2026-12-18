"""Common interface for data-source adapters.

An adapter is split in two so it can be tested without the network:

    fetch_raw()  -> whatever the source returns (talks to the network)
    parse(raw)   -> list[IpoRecord]             (pure function, fixture-tested)

To add a source: create one module in this package, subclass
IpoListingAdapter, decorate it with @register, and add a block under
`sources:` in config.yaml. See README "Adding a data source".
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from ..config import AppConfig, SourceConfig
from ..models import Board, IpoStatus
from .http import PoliteHttpClient


# Fields an adapter may report about an IPO. Keep in sync with models.Ipo.
IPO_FIELDS: tuple[str, ...] = (
    "company_name", "board", "exchanges", "symbol", "isin", "sector",
    "price_band_low", "price_band_high", "issue_price", "issue_size_cr",
    "fresh_issue_cr", "ofs_cr", "lot_size", "open_date", "close_date",
    "allotment_date", "listing_date", "lead_managers", "registrar",
)


class IpoRecord(BaseModel):
    """One IPO as one source sees it. None means 'this source did not say',
    never zero."""

    source: str
    external_id: str                       # the source's own stable key
    source_url: str | None = None
    fetched_at: datetime

    company_name: str
    board: Board | None = None
    exchanges: list[str] | None = None
    symbol: str | None = None
    isin: str | None = None
    sector: str | None = None
    price_band_low: float | None = None
    price_band_high: float | None = None
    issue_price: float | None = None
    issue_size_cr: float | None = None
    fresh_issue_cr: float | None = None
    ofs_cr: float | None = None
    lot_size: int | None = None
    open_date: date | None = None
    close_date: date | None = None
    allotment_date: date | None = None
    listing_date: date | None = None
    lead_managers: list[str] | None = None
    registrar: str | None = None
    reported_status: IpoStatus | None = None   # only WITHDRAWN is acted on
    # Grey market premium shown alongside the listing, if the source shows one.
    # Stored as a timestamped GmpObservation, never as an IPO field.
    gmp_rs: float | None = None
    gmp_pct: float | None = None

    raw: dict[str, Any] = Field(default_factory=dict, exclude=True)

    def field_values(self) -> dict[str, Any]:
        """Non-null reported fields, JSON-friendly."""
        out: dict[str, Any] = {}
        for f in IPO_FIELDS:
            v = getattr(self, f)
            if v is None:
                continue
            if isinstance(v, date):
                v = v.isoformat()
            elif isinstance(v, Board):
                v = v.value
            out[f] = v
        return out


class SourceAdapter(ABC):
    name: ClassVar[str]
    kind: ClassVar[str]
    #: Short note on the terms under which this source is used. Shown in /sources.
    terms_note: ClassVar[str] = ""

    def __init__(self, cfg: SourceConfig, http: PoliteHttpClient | None, name: str | None = None) -> None:
        self.cfg = cfg
        self.http = http
        if name:
            self.name = name  # type: ignore[misc]  # one generic class serving several sources


class IpoListingAdapter(SourceAdapter):
    kind = "ipo_listing"

    @abstractmethod
    def fetch_raw(self) -> Any: ...

    @abstractmethod
    def parse(self, raw: Any, fetched_at: datetime) -> list[IpoRecord]: ...

    def fetch(self, fetched_at: datetime) -> list[IpoRecord]:
        return self.parse(self.fetch_raw(), fetched_at)


REGISTRY: dict[str, type[SourceAdapter]] = {}


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    if cls.name in REGISTRY:
        raise ValueError(f"duplicate adapter name {cls.name}")
    REGISTRY[cls.name] = cls
    return cls


def enabled_adapters(config: AppConfig, kind: str, http: PoliteHttpClient | None) -> list[SourceAdapter]:
    from . import load_all

    load_all()  # import adapter modules so @register has run

    out = []
    for name, scfg in config.sources.items():
        if not scfg.enabled:
            continue
        cls = REGISTRY.get(scfg.adapter or name)
        if cls is None:
            raise ValueError(f"source {name!r}: unknown adapter {scfg.adapter or name!r}")
        if cls.kind == kind:
            out.append(cls(scfg, http, name=name))
    return out
