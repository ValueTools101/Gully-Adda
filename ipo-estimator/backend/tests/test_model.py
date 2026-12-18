"""Model tests: walk-forward never sees the future, listing-day data never becomes a feature,
and the end-to-end path (history -> train -> estimate -> website) works."""
import json
import re
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.importers import import_csv
from app.ml import baseline
from app.models import Estimate, GmpObservation, Ipo, ModelRun

from .conftest import NOW


def history(n=24):
    """Fictional past listings: gain = 0.8 * GMP% + noise-free subscription effect."""
    ipos, outs, subs, gmps = (["company_name,board,issue_price,listing_date"], ["company_name,board,listing_open_price"],
                              ["company_name,board,as_of,total"], ["company_name,board,observed_at,gmp_pct"])
    d0 = date(2026, 1, 5)
    words = ("Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliett Kilo Lima Mike November Oscar Papa "
             "Quebec Romeo Sierra Tango Uniform Victor Whiskey Xray").split()
    for i in range(n):
        name, ld = f"{words[i]}field Fixture", d0 + timedelta(days=7 * i)
        gmp = (i * 7) % 40 - 5
        gain = round(0.8 * gmp + 2, 2)
        ipos.append(f"{name},MAINBOARD,100,{ld}")
        outs.append(f"{name},MAINBOARD,{100 + gain}")
        subs.append(f"{name},MAINBOARD,{ld - timedelta(days=3)},{1 + i}")
        gmps.append(f"{name},MAINBOARD,{ld - timedelta(days=1)},{gmp}")
    return {k: "\n".join(v) + "\n" for k, v in zip(("ipos", "outcomes", "subscription", "gmp"), (ipos, outs, subs, gmps))}


def load(session, config, n=24):
    for kind, text in history(n).items():
        res = import_csv(session, kind, text, config, now=NOW)
        assert res.errors == [], (kind, res.errors)


def test_listing_day_gmp_is_never_a_feature(session, config):
    load(session, config, 12)
    ipo = session.scalar(select(Ipo).where(Ipo.company_name == "Foxtrotfield Fixture"))
    # sneak a listing-day GMP past the importer's guard: the feature builder must still ignore it
    session.add(GmpObservation(ipo_id=ipo.id, observed_at=baseline.listing_cutoff(ipo.listing_date) + timedelta(hours=2),
                               gmp_pct=999.0, source="leak-test"))
    session.commit()
    row = next(r for r in baseline.training_rows(session) if r["ipo_id"] == ipo.id)
    assert row["gmp_pct"] != 999.0 and row["gmp_source"] != "leak-test"


def test_walk_forward_uses_only_earlier_listings(session, config, monkeypatch):
    load(session, config)
    rows = baseline.training_rows(session)
    seen = []
    real_fit = baseline.fit
    def spy(cand, train, **kw):
        seen.append((cand, [t["listing_date"] for t in train]))
        return real_fit(cand, train, **kw)
    monkeypatch.setattr(baseline, "fit", spy)
    baseline.walk_forward(rows)
    # every fit during the walk is on a strict prefix in time
    i = 0
    for r in rows:
        for _ in baseline.CANDIDATES:
            cand, dates = seen[i]; i += 1
            assert all(d < r["listing_date"] for d in dates)


def test_train_reports_honestly_and_estimates(session, config):
    load(session, config)
    run = baseline.train(session, now=NOW)
    bt = json.loads(run.metrics_json)
    c = bt["candidates"]
    # gain is exactly linear in GMP here, so the GMP regression must beat the naive average
    assert c["gmp_sub_ridge"]["common"]["mae"] < c["recent_avg"]["common"]["mae"]
    assert run.beats_baseline and run.active
    # current IPO with GMP and subscription gets an estimate with a range and inputs recorded
    import_csv(session, "ipos", "company_name,board,price_band_low,price_band_high,open_date,close_date\n"
               f"Fixture Now Ltd,MAINBOARD,95,100,{NOW.date()},{NOW.date() + timedelta(days=2)}\n"
               f"Fixture Now SME Ltd,SME,95,100,{NOW.date()},{NOW.date() + timedelta(days=2)}\n", config, now=NOW)
    import_csv(session, "gmp", f"company_name,board,observed_at,gmp_rs\nFixture Now Ltd,MAINBOARD,{NOW.date()},20\n", config, now=NOW)
    s1 = baseline.estimate_all(session, now=NOW)
    assert s1["written"] == 1 and "Fixture Now SME Ltd" in s1["skipped"]
    e = session.scalar(select(Estimate))
    assert e.low_pct < e.gain_pct < e.high_pct and e.stage == "DURING_BIDDING"
    assert json.loads(e.inputs_json)["gmp_pct"] == 20.0
    # unchanged inputs -> no duplicate; new subscription -> a new estimate in the history
    assert baseline.estimate_all(session, now=NOW)["written"] == 0
    import_csv(session, "subscription", f"company_name,board,as_of,total\nFixture Now Ltd,MAINBOARD,{NOW.date()},5\n", config, now=NOW)
    assert baseline.estimate_all(session, now=NOW + timedelta(minutes=30))["written"] == 1
    assert len(session.scalars(select(Estimate)).all()) == 2


def test_not_enough_history_says_so(session, config):
    load(session, config, 4)
    run = baseline.train(session, now=NOW)
    assert not run.beats_baseline
    assert "Nothing beat the naive baseline" in run.note or "No model" in run.note
