from datetime import date

import pytest

from app.adapters.html_table import HtmlTableAdapter, LayoutChanged, extract_tables, map_headers
from app.config import SourceConfig
from app.models import Board

from .conftest import FIXTURES, NOW


def parse(file, **options):
    a = HtmlTableAdapter(SourceConfig(enabled=True, options=options), None, name="agg")
    html = (FIXTURES / file).read_text()
    return {r.company_name: r for r in a.parse({"url": "https://agg.test/x", "html": html}, NOW)}


def test_script_content_ignored_and_tables_found():
    tables = extract_tables((FIXTURES / "aggregator_table.html").read_text())
    assert len(tables) == 2 and tables[0] == [["Home", "Reports"]]


def test_header_mapping():
    m = map_headers(["IPO Name", "GMP (₹)", "Price (₹)", "Est Listing", "IPO Size (₹ in cr)", "Lot",
                     "Open", "Close", "BoA Dt", "Listing"])
    assert m == {"company_name": 0, "gmp": 1, "price_band": 2, "issue_size_cr": 4, "lot_size": 5,
                 "open_date": 6, "close_date": 7, "allotment_date": 8, "listing_date": 9}
    # size without crore units is not mapped (could be shares)
    assert "issue_size_cr" not in map_headers(["Company", "Issue Size", "Open"])
    # "Listing at" is an exchange column, not a date
    m2 = map_headers(["Company", "Listing At", "Open Date"])
    assert m2.get("board") == 1 and "listing_date" not in m2


def test_aggregator_rows():
    r = parse("aggregator_table.html")
    assert set(r) == {"Fixture Alpha Engineering", "Fixture Beta Foods", "Fixture Epsilon Pharma",
                      "Fixture Old Listed Ltd"}
    a = r["Fixture Alpha Engineering"]
    assert (a.gmp_rs, a.gmp_pct, a.price_band_high, a.lot_size, a.issue_size_cr) == (38, 15.08, 252, 59, 315)
    assert (a.open_date, a.close_date, a.allotment_date, a.listing_date) == (
        date(2026, 12, 22), date(2026, 12, 24), date(2026, 12, 26), date(2026, 12, 30))
    assert a.board is None                     # source didn't say; never guessed
    b = r["Fixture Beta Foods"]
    assert b.board == Board.SME and b.exchanges == ["NSE"] and b.gmp_rs is None
    e = r["Fixture Epsilon Pharma"]
    assert e.gmp_rs == -5 and e.close_date == date(2027, 1, 2)   # year rolled over correctly
    assert e.exchanges == ["BSE"]


def test_bse_style_table():
    r = parse("bse_table.html", exchanges=["BSE"])
    z = r["FIXTURE ZETA TEXTILES LIMITED"]
    assert z.board == Board.SME and z.price_band_low == z.price_band_high == 48
    a = r["FIXTURE ALPHA ENGINEERING LIMITED"]
    assert a.board == Board.MAINBOARD and a.open_date == date(2026, 12, 22) and a.exchanges == ["BSE"]


def test_layout_change_fails_loudly():
    a = HtmlTableAdapter(SourceConfig(), None, name="agg")
    with pytest.raises(LayoutChanged, match="JavaScript"):
        a.parse({"url": "u", "html": "<div id='root'></div><table><tr><td>x</td></tr></table>"}, NOW)
    with pytest.raises(LayoutChanged, match="url is not set"):
        a.fetch_raw()


def test_discovery_stores_gmp_only_before_listing(session, config):
    from sqlalchemy import select
    from app.models import GmpObservation, Ipo
    from app.services.discovery import run_discovery
    from .conftest import TODAY

    class Agg(HtmlTableAdapter):
        def fetch_raw(self):
            return {"url": "https://agg.test/x", "html": (FIXTURES / "aggregator_table.html").read_text()}

    run_discovery(session, config, adapters=[Agg(SourceConfig(enabled=True), None, name="agg")], now=NOW, today=TODAY)
    obs = {session.get(Ipo, g.ipo_id).company_name: g for g in session.scalars(select(GmpObservation)).all()}
    assert set(obs) == {"Fixture Alpha Engineering", "Fixture Epsilon Pharma"}   # Old Listed: listed 17 Dec
    assert obs["Fixture Alpha Engineering"].observed_at == NOW and obs["Fixture Alpha Engineering"].source == "agg"
    run_discovery(session, config, adapters=[Agg(SourceConfig(enabled=True), None, name="agg")], now=NOW, today=TODAY)
    assert len(session.scalars(select(GmpObservation)).all()) == 2   # same fetch time: no duplicate
