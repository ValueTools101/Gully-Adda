from datetime import date, datetime, timezone

import pytest
from sqlalchemy import func, select

from app.importers import import_csv, parse_ist_datetime
from app.models import AnchorInvestor, GmpObservation, Ipo, JobRun, JobStatus, ListingOutcome, SubscriptionSnapshot
from app.services.quality import build_report, to_markdown

from .conftest import NOW

IPOS = """company_name,board,symbol,isin,issue_price,price_band_low,price_band_high,lot_size,open_date,close_date,allotment_date,listing_date
Fixture Hist One Ltd,MAINBOARD,FXH1,INE000A01011,100,95,100,150,2024-03-04,2024-03-06,2024-03-07,2024-03-11
Fixture Hist Two Ltd,SME,FXH2,,50,,,2000,2025-06-02,2025-06-04,2025-06-05,2025-06-09
Fixture Hist Three Ltd,MAINBOARD,,,,200,210,70,2026-01-12,2026-01-14,,2026-01-19
"""


def load_ipos(session, config):
    res = import_csv(session, "ipos", IPOS, config, now=NOW)
    assert res.committed and res.errors == [] and res.imported == 3
    return res


def count(session, model):
    return session.scalar(select(func.count(model.id)))


def test_ist_datetime_parsing():
    assert parse_ist_datetime("2024-03-06 17:00") == datetime(2024, 3, 6, 11, 30, tzinfo=timezone.utc)
    # date-only means "known by end of that day": 23:59 IST
    assert parse_ist_datetime("2024-03-06") == datetime(2024, 3, 6, 18, 29, tzinfo=timezone.utc)
    assert parse_ist_datetime("06/13/2024") is None


def test_outcomes_compute_gains_and_fill_missing_fields(session, config):
    load_ipos(session, config)
    csv = """company_name,board,listing_date,issue_price,listing_open_price,day1_close_price
Fixture Hist One Ltd,MAINBOARD,2024-03-11,,120,126.5
Fixture Hist Three,MAINBOARD,,210,199.5,
Fixture Hist Two Ltd,SME,2025-06-10,,60,
Unknown Co,SME,,,10,
Fixture Hist One Ltd,MAINBOARD,,99,120,
"""
    res = import_csv(session, "outcomes", csv, config, now=NOW)
    one = session.scalar(select(ListingOutcome).join(Ipo).where(Ipo.symbol == "FXH1"))
    assert (one.listing_gain_pct, one.day1_close_gain_pct) == (20.0, 26.5)
    three = session.scalar(select(Ipo).where(Ipo.company_name.like("%Three%")))
    assert three.issue_price == 210            # filled from the outcomes file, with provenance
    assert any(f.source == "outcomes_csv" and f.field == "issue_price" for f in three.field_sources)
    assert session.scalar(select(ListingOutcome).where(ListingOutcome.ipo_id == three.id)).listing_gain_pct == -5.0
    errs = {(e["row"], e["column"]) for e in res.errors}
    assert (4, "listing_date") in errs          # conflicts with IPO record
    assert (5, None) in errs                    # unknown IPO
    assert (6, "issue_price") in errs           # conflicts with IPO record
    assert count(session, ListingOutcome) == 2
    # re-import is idempotent
    import_csv(session, "outcomes", csv, config, now=NOW)
    assert count(session, ListingOutcome) == 2


def test_subscription_wide_to_long_and_window(session, config):
    load_ipos(session, config)
    csv = """company_name,board,symbol,as_of,qib,nii,bnii,snii,retail,employee,shareholder,total,applications,source_name
Fixture Hist One Ltd,MAINBOARD,FXH1,2024-03-04 17:00,0.5,1.2,,,2.1,,,1.3,250000,
Fixture Hist One Ltd,MAINBOARD,FXH1,2024-03-06,80.2,40.1,45,30,12,3,,45.6,1500000,
Fixture Hist One Ltd,MAINBOARD,FXH1,2024-03-07,90,,,,,,,50,,
Fixture Hist One Ltd,MAINBOARD,FXH1,2024-03-06,abc,,,,,,,,,
"""
    res = import_csv(session, "subscription", csv, config, now=NOW)
    assert count(session, SubscriptionSnapshot) == 4 + 7
    assert {(e["row"], e["column"]) for e in res.errors} >= {(4, "as_of"), (5, "qib")}
    total = session.scalar(select(SubscriptionSnapshot).where(
        SubscriptionSnapshot.category == "TOTAL", SubscriptionSnapshot.times_subscribed == 45.6))
    assert total.applications == 1500000
    import_csv(session, "subscription", csv, config, now=NOW)
    assert count(session, SubscriptionSnapshot) == 11


def test_gmp_leakage_guard_and_consistency(session, config):
    load_ipos(session, config)
    csv = """company_name,board,observed_at,gmp_rs,gmp_pct,source_name
Fixture Hist One Ltd,MAINBOARD,2024-03-04,15,15,
Fixture Hist One Ltd,MAINBOARD,2024-03-08 18:00,22,,grey_desk
Fixture Hist One Ltd,MAINBOARD,2024-03-11 09:00,25,,
Fixture Hist One Ltd,MAINBOARD,2024-03-05,15,40,
Fixture Hist Two Ltd,SME,2025-06-03,,,
Fixture Hist Two Ltd,SME,2025-06-03,-4,,
"""
    res = import_csv(session, "gmp", csv, config, now=NOW)
    errs = {(e["row"], e["column"]) for e in res.errors}
    assert (4, "observed_at") in errs           # listing day -> rejected (leakage)
    assert (5, "gmp_pct") in errs               # 15 Rs on 100 is not 40%
    assert (6, None) in errs                    # no value
    assert count(session, GmpObservation) == 3
    assert session.scalar(select(GmpObservation).where(GmpObservation.gmp_rs == -4)) is not None


def test_anchors_replace_and_date_rule(session, config):
    load_ipos(session, config)
    csv = """company_name,board,allocation_date,investor_name,investor_type,shares,amount_cr
Fixture Hist One Ltd,MAINBOARD,2024-03-01,Fixture MF,MF,100000,1.0
Fixture Hist One Ltd,MAINBOARD,2024-03-01,Fixture Insurer,Insurance,50000,0.5
Fixture Hist One Ltd,MAINBOARD,2024-03-04,Late Fund,MF,1,0.01
"""
    res = import_csv(session, "anchors", csv, config, now=NOW)
    assert [(e["row"], e["column"]) for e in res.errors] == [(4, "allocation_date")]
    import_csv(session, "anchors", csv, config, now=NOW)
    assert count(session, AnchorInvestor) == 2


def test_strict_mode_rejects_whole_file(session, config):
    load_ipos(session, config)
    csv = "company_name,board,listing_open_price\nFixture Hist One Ltd,MAINBOARD,120\nUnknown,SME,5\n"
    res = import_csv(session, "outcomes", csv, config, strict=True, now=NOW)
    assert not res.committed and count(session, ListingOutcome) == 0
    run = session.scalar(select(JobRun).where(JobRun.job_name == "import:outcomes"))
    assert run.status == JobStatus.FAILED


def test_missing_required_column_rejected(session, config):
    res = import_csv(session, "gmp", "company_name,gmp_rs\nX,5\n", config, now=NOW)
    assert not res.committed and "observed_at" in res.errors[0]["error"]


def test_quality_report(session, config):
    load_ipos(session, config)
    import_csv(session, "outcomes", "company_name,board,listing_open_price\n"
               "Fixture Hist One Ltd,MAINBOARD,120\nFixture Hist Two Ltd,SME,98\n", config, now=NOW)
    import_csv(session, "gmp", "company_name,board,observed_at,gmp_rs\nFixture Hist One Ltd,MAINBOARD,2024-03-05,18\n",
               config, now=NOW)
    # an inconsistent IPO and a near-duplicate, written directly to bypass validation
    session.add(Ipo(company_name="Fixture Broken Dates", normalized_name="fixture broken dates",
                    open_date=date(2025, 1, 10), close_date=date(2025, 1, 8)))
    session.add(Ipo(company_name="Fixture Hist One", normalized_name="fixture hist one x",
                    open_date=date(2024, 3, 4)))
    session.commit()
    r = build_report(session, now=NOW)
    assert r["stats"]["outcomes"] == 2 and r["outcomes_per_year"] == {"2024": {"MAINBOARD": 1}, "2025": {"SME": 1}}
    assert r["acceptance"]["meets_min_years"] is False
    assert r["acceptance"]["gmp_sufficient_for_gmp_model"] is False
    assert any("SME opening cap" in (o.get("note") or "") for o in r["outliers"])   # 96% SME gain
    assert any("close_date before open_date" in d["issue"] for d in r["date_inconsistencies"])
    assert any("similar name" in d["reason"] for d in r["possible_duplicates"])
    assert "Fixture Hist Three" in " ".join(r["coverage"]["listed_without_outcome"])
    assert len(r["coverage"]["with_outcome_without_subscription"]) == 2
    md = to_markdown(r)
    assert "does NOT meet" in md and "too sparse for a GMP model" in md


def test_shipped_config_sources_all_resolve():
    from app.adapters.base import enabled_adapters
    from app.config import load_app_config
    from pathlib import Path
    cfg = load_app_config(Path(__file__).parents[1] / "config.yaml")
    names = sorted(a.name for a in enabled_adapters(cfg, "ipo_listing", None))
    assert names == ["bse", "chittorgarh", "investorgain", "manual_csv", "nse"]


def test_templates_match_importer_columns():
    from app.importers import COLUMNS
    from pathlib import Path
    t = Path(__file__).parents[1] / "templates"
    for kind, file in {"outcomes": "listing_outcomes.csv", "subscription": "subscription_history.csv",
                       "gmp": "gmp_history.csv", "anchors": "anchor_investors.csv"}.items():
        assert (t / file).read_text().strip().split(",") == COLUMNS[kind]


def test_metrics_import_validates_and_is_idempotent(session, config):
    from app.models import IpoMetric
    load_ipos(session, config)
    csv = """company_name,board,metric,period,value,text,source_name,source_url,observed_at,note
Fixture Hist One Ltd,MAINBOARD,revenue_cr,FY2023,120.5,,Prospectus p.210,https://example.invalid/rhp,2024-03-01,
Fixture Hist One Ltd,MAINBOARD,revenue_cr,FY2023,118,,Site B,,2024-03-02,rounded
Fixture Hist One Ltd,MAINBOARD,pat_margin_pct,h1fy2024,9.1,,Site B,,,
Fixture Hist One Ltd,MAINBOARD,business,,,Makes widgets,Site B,,,
Fixture Hist One Ltd,MAINBOARD,made_up_metric,FY2023,1,,Site B,,,
Fixture Hist One Ltd,MAINBOARD,revenue_cr,2023,1,,Site B,,,
Fixture Hist One Ltd,MAINBOARD,revenue_cr,FY2023,abc,,Site B,,,
Fixture Hist One Ltd,MAINBOARD,business,,,,Site B,,,
Fixture Hist One Ltd,MAINBOARD,pe_ratio,,30,,,,,
Unknown Co,SME,pe_ratio,,30,,Site B,,,
"""
    res = import_csv(session, "metrics", csv, config, now=NOW)
    assert res.imported == 4
    errs = {(e["row"], e["column"]) for e in res.errors}
    assert errs == {(6, "metric"), (7, "period"), (8, "value"), (9, "text"), (10, "source_name"), (11, None)}
    assert session.scalar(select(IpoMetric).where(IpoMetric.metric == "pat_margin_pct")).period == "H1FY2024"
    # same metric/period/source again updates instead of duplicating
    res2 = import_csv(session, "metrics", csv, config, now=NOW)
    assert (res2.imported, res2.updated) == (0, 4)
    assert count(session, IpoMetric) == 4
