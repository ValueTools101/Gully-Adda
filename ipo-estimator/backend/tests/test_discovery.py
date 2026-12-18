import json
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.adapters.base import IpoListingAdapter
from app.adapters.manual_csv import ManualCsvAdapter
from app.adapters.nse import NseIpoAdapter
from app.config import SourceConfig
from app.models import Board, Ipo, IpoFieldSource, IpoStatus, JobRun, JobStatus
from app.services.discovery import run_discovery
from app.services.merge import compute_status, field_conflicts

from .conftest import FIXTURES, NOW, TODAY


class FixtureNse(NseIpoAdapter):
    def fetch_raw(self):
        return json.loads((FIXTURES / "nse_raw.json").read_text())


class FixtureCsv(ManualCsvAdapter):
    def __init__(self, text):
        super().__init__(SourceConfig(enabled=True, priority=100), None)
        self.text = text

    def fetch_raw(self):
        return self.text


class Broken(IpoListingAdapter):
    name = "broken"
    def fetch_raw(self):
        raise RuntimeError("layout changed")
    def parse(self, raw, fetched_at):
        return []


def adapters(csv_text=None):
    out = [FixtureNse(SourceConfig(enabled=True, priority=80), None)]
    out.append(FixtureCsv(csv_text if csv_text is not None else (FIXTURES / "manual_valid.csv").read_text()))
    return out


def by_name(session, fragment):
    return session.scalar(select(Ipo).where(Ipo.company_name.like(f"%{fragment}%")))


def test_dedup_across_sources_and_priority_merge(session, config):
    run = run_discovery(session, config, adapters=adapters(), now=NOW, today=TODAY)
    assert run.status == JobStatus.SUCCESS
    # NSE: Alpha, Beta, Withdrawn, Gamma. CSV: Alpha (dup), Delta -> 5 IPOs
    assert session.scalar(select(func.count(Ipo.id))) == 5
    alpha = by_name(session, "Alpha")
    assert {r.source for r in alpha.source_refs} == {"nse", "manual_csv"}
    # manual CSV (priority 100) wins on name, NSE-only fields still filled
    assert alpha.company_name == "Fixture Alpha Engineering Ltd."
    assert alpha.issue_size_cr == 315 and alpha.lot_size == 59 and alpha.board == Board.MAINBOARD
    assert alpha.status == IpoStatus.UPCOMING
    assert "company_name" in field_conflicts(alpha)
    assert "lot_size" not in field_conflicts(alpha)


def test_every_field_has_provenance(session, config):
    run_discovery(session, config, adapters=adapters(), now=NOW, today=TODAY)
    alpha = by_name(session, "Alpha")
    for field in ("price_band_high", "lot_size", "open_date", "issue_size_cr"):
        rows = [fs for fs in alpha.field_sources if fs.field == field]
        assert rows and all(r.fetched_at == NOW for r in rows)
    assert any(fs.source_url and "nseindia" in fs.source_url for fs in alpha.field_sources)


def test_rerun_is_idempotent(session, config):
    run_discovery(session, config, adapters=adapters(), now=NOW, today=TODAY)
    n_ipos = session.scalar(select(func.count(Ipo.id)))
    n_fs = session.scalar(select(func.count(IpoFieldSource.id)))
    run_discovery(session, config, adapters=adapters(), now=NOW + timedelta(hours=4), today=TODAY)
    assert session.scalar(select(func.count(Ipo.id))) == n_ipos
    assert session.scalar(select(func.count(IpoFieldSource.id))) == n_fs
    assert by_name(session, "Alpha").last_seen_at == NOW + timedelta(hours=4)


def test_status_from_dates_and_withdrawn(session, config):
    run_discovery(session, config, adapters=adapters(), now=NOW, today=TODAY)
    assert by_name(session, "Gamma").status == IpoStatus.OPEN          # 16-18 Dec, today 18 Dec
    assert by_name(session, "Withdrawn").status == IpoStatus.WITHDRAWN
    gamma = by_name(session, "Gamma")
    assert compute_status(gamma, date(2026, 12, 19)) == IpoStatus.CLOSED
    alpha = by_name(session, "Alpha")
    assert compute_status(alpha, date(2026, 12, 30)) == IpoStatus.LISTED


def test_failing_source_isolated_and_recorded(session, config):
    run = run_discovery(session, config, adapters=[Broken(SourceConfig(), None), *adapters()], now=NOW, today=TODAY)
    assert run.status == JobStatus.PARTIAL
    assert run.details["sources"] == {"broken": "FAILED", "nse": "SUCCESS", "manual_csv": "SUCCESS"}
    failed = session.scalar(select(JobRun).where(JobRun.source == "broken"))
    assert failed.status == JobStatus.FAILED and "layout changed" in failed.error
    assert session.scalar(select(func.count(Ipo.id))) == 5


def test_csv_row_errors_mark_partial(session, config):
    run = run_discovery(session, config, adapters=[FixtureCsv((FIXTURES / "manual_bad.csv").read_text())],
                        now=NOW, today=TODAY)
    csv_run = session.scalar(select(JobRun).where(JobRun.source == "manual_csv"))
    assert csv_run.status == JobStatus.PARTIAL and len(csv_run.details["row_errors"]) >= 9
    assert run.status == JobStatus.SUCCESS   # the source ran; its rows had problems
    assert session.scalar(select(func.count(Ipo.id))) == 1


def test_summary_survives_several_failures(session, config):
    b1, b2 = Broken(SourceConfig(), None, name="b1"), Broken(SourceConfig(), None, name="b2")
    run = run_discovery(session, config, adapters=[b1, *adapters(), b2], now=NOW, today=TODAY)
    assert run.details["sources"] == {"b1": "FAILED", "nse": "SUCCESS", "manual_csv": "SUCCESS", "b2": "FAILED"}
    assert run.status == JobStatus.PARTIAL


def test_no_sources_enabled_is_a_failure(session, config):
    run = run_discovery(session, config, adapters=[], now=NOW, today=TODAY)
    assert run.status == JobStatus.FAILED and "no ipo_listing sources" in run.error


def test_same_name_different_board_not_merged(session, config):
    csv = ("company_name,board,open_date\n"
           "Fixture Alpha Engineering Limited,SME,2026-12-22\n")
    run_discovery(session, config, adapters=adapters(csv), now=NOW, today=TODAY)
    alphas = session.scalars(select(Ipo).where(Ipo.company_name.like("%Alpha%"))).all()
    assert sorted(a.board.value for a in alphas) == ["MAINBOARD", "SME"]


def test_same_name_years_apart_not_merged(session, config):
    csv = ("company_name,board,open_date\n"
           "Fixture Alpha Engineering Limited,MAINBOARD,2025-03-01\n")
    run_discovery(session, config, adapters=adapters(csv), now=NOW, today=TODAY)
    assert len(session.scalars(select(Ipo).where(Ipo.company_name.like("%Alpha%"))).all()) == 2


def test_enabled_adapters_follow_config(config):
    from app.adapters.base import enabled_adapters
    names = [a.name for a in enabled_adapters(config, "ipo_listing", None)]
    assert names == ["manual_csv"]          # nse disabled by default
    config.sources["nse"].enabled = True
    assert sorted(a.name for a in enabled_adapters(config, "ipo_listing", None)) == ["manual_csv", "nse"]
