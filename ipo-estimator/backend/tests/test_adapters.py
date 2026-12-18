import json

from app.adapters.manual_csv import parse_manual_csv
from app.adapters.nse import NseIpoAdapter
from app.config import SourceConfig
from app.models import Board, IpoStatus
from datetime import date

from .conftest import FIXTURES, NOW


def nse_records():
    raw = json.loads((FIXTURES / "nse_raw.json").read_text())
    return {r.symbol or r.company_name: r for r in NseIpoAdapter(SourceConfig(), None).parse(raw, NOW)}


def test_nse_parse_fixture():
    recs = nse_records()
    assert set(recs) == {"FXALPHA", "FXBETA", "FXGONE", "FXGAMMA"}   # blank row skipped
    a = recs["FXALPHA"]
    assert (a.board, a.price_band_low, a.price_band_high, a.lot_size) == (Board.MAINBOARD, 240, 252, 59)
    assert (a.open_date, a.close_date) == (date(2026, 12, 22), date(2026, 12, 24))
    assert a.issue_size_cr is None          # NSE issueSize is a share count: never mapped to crore
    assert recs["FXBETA"].board == Board.SME and recs["FXBETA"].price_band_high == 95
    gone = recs["FXGONE"]
    assert gone.reported_status == IpoStatus.WITHDRAWN and gone.open_date is None
    assert gone.price_band_low is None
    assert recs["FXGAMMA"].source_url.endswith("ipo-current-issue")


def test_nse_external_id_stable():
    assert nse_records()["FXALPHA"].external_id == nse_records()["FXALPHA"].external_id


def test_manual_csv_valid():
    recs, errors = parse_manual_csv((FIXTURES / "manual_valid.csv").read_text(), "manual_csv", NOW)
    assert errors == []
    alpha, delta = recs
    assert alpha.lead_managers == ["Fixture Capital", "Example Securities"]
    assert alpha.exchanges == ["NSE", "BSE"] and alpha.issue_size_cr == 315
    assert delta.price_band_low is None and delta.lot_size is None   # blanks stay missing


def test_manual_csv_reports_every_problem_and_keeps_good_rows():
    recs, errors = parse_manual_csv((FIXTURES / "manual_bad.csv").read_text(), "manual_csv", NOW)
    assert [r.company_name for r in recs] == ["Good Co"]
    by_row = {(e["row"], e["column"]) for e in errors}
    expected = {(2, "board"), (3, "price_band_low"), (4, "close_date"), (5, "open_date"), (6, "lot_size"),
                (7, "isin"), (8, "status"), (9, "issue_size_cr"), (10, "company_name")}
    assert expected <= by_row


def test_manual_csv_missing_required_column():
    recs, errors = parse_manual_csv("company_name,sector\nX,Y\n", "manual_csv", NOW)
    assert recs == [] and "board" in errors[0]["error"]


def test_template_is_parseable_and_has_all_columns():
    from app.adapters.manual_csv import COLUMNS
    from pathlib import Path
    tpl = Path(__file__).parents[1] / "templates" / "manual_upcoming_ipos.csv"
    assert tpl.read_text().strip().split(",") == COLUMNS


def test_manual_csv_allows_zero_ofs_only():
    ok, errs = parse_manual_csv("company_name,board,issue_size_cr,fresh_issue_cr,ofs_cr\nX Ltd,SME,70,70,0\n", "m", NOW)
    assert errs == [] and ok[0].ofs_cr == 0
    _, errs = parse_manual_csv("company_name,board,price_band_low\nX Ltd,SME,0\n", "m", NOW)
    assert errs and errs[0]["column"] == "price_band_low"
