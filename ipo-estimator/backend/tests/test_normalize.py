from datetime import date

from app.services.normalize import (
    normalize_company_name, parse_date, parse_isin, parse_number, parse_price_band,
)


def test_company_name_normalisation_merges_spellings():
    a = normalize_company_name("Fixture Alpha Engineering Limited")
    assert a == normalize_company_name("FIXTURE ALPHA ENGINEERING LTD.")
    assert a == normalize_company_name("Fixture Alpha Engineering Ltd IPO")
    assert normalize_company_name("A & B Foods") == normalize_company_name("A and B Foods Pvt Ltd")


def test_parse_date_formats_and_missing():
    assert parse_date("22-Dec-2026") == date(2026, 12, 22)
    assert parse_date("2026-12-22") == date(2026, 12, 22)
    assert parse_date("22/12/2026") == date(2026, 12, 22)
    for missing in ("", "-", "TBA", None, "to be announced"):
        assert parse_date(missing) is None
    assert parse_date("13/22/2026") is None   # unreadable -> missing, never guessed


def test_parse_numbers_and_bands():
    assert parse_number("Rs. 1,234.5") == 1234.5
    assert parse_number("abc") is None
    assert parse_price_band("Rs.240 to Rs.252") == (240.0, 252.0)
    assert parse_price_band("₹ 252 - 240") == (240.0, 252.0)
    assert parse_price_band("Rs.95") == (95.0, 95.0)
    assert parse_price_band("") == (None, None)
    assert parse_price_band("1 2 3") == (None, None)


def test_isin_validation():
    assert parse_isin(" ine123a01016 ") == "INE123A01016"
    assert parse_isin("US1234567890") is None
