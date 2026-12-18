import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import DISCLAIMER
from app.api.main import app
from app.db import get_session
from app.importers import import_csv
from app.services.discovery import run_discovery
from app.web import auth

from .conftest import NOW, TODAY
from .test_discovery import adapters

PW = "family-test-pw"


@pytest.fixture
def web(engine, config):
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        run_discovery(s, config, adapters=adapters(), now=NOW, today=TODAY)
        import_csv(s, "ipos", "company_name,board,issue_price,open_date,close_date,listing_date\n"
                   "Fixture Past Co,SME,50,2025-02-03,2025-02-05,2025-02-10\n", config, now=NOW)
        import_csv(s, "outcomes", "company_name,board,listing_open_price,day1_close_price\n"
                   "Fixture Past Co,SME,60,62\n", config, now=NOW)
    def override():
        with Session() as s:
            yield s
    app.dependency_overrides[get_session] = override
    auth.guard = auth.LoginGuard()
    yield TestClient(app)
    app.dependency_overrides.clear()


def login(c, pw=PW):
    return c.post("/login", data={"password": pw, "next": "/"}, follow_redirects=False)


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_pages_require_login(web):
    for path in ("/", "/past", "/status", "/data", "/ipo/1", "/data/templates/gmp_history.csv"):
        r = web.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert DISCLAIMER in web.get("/login").text


def test_wrong_password_and_lockout(web):
    for _ in range(auth.MAX_FAILURES):
        assert login(web, "nope").status_code == 401
    r = login(web)                    # right password, but locked now
    assert r.status_code == 401 and "Too many wrong attempts" in r.text
    assert web.get("/", follow_redirects=False).status_code == 303


def test_open_redirect_blocked(web):
    r = web.post("/login", data={"password": PW, "next": "//evil.example/x"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_dashboard_and_disclaimer_on_every_page(web):
    assert login(web).status_code == 303
    home = web.get("/").text
    for name in ("Fixture Alpha Engineering Ltd.", "Fixture Gamma Fintech Limited", "Fixture Beta Foods Ltd"):
        assert name in home
    assert "Open now" in home and "Upcoming" in home
    assert "Withdrawn" not in home     # withdrawn IPOs are not listed on the dashboard
    sme = web.get("/?board=SME").text
    assert "Fixture Beta Foods" in sme and "Fixture Alpha" not in sme
    for path in ("/", "/past", "/status", "/data", "/ipo/1"):
        r = web.get(path)
        assert r.status_code == 200 and DISCLAIMER in r.text, path


def test_detail_shows_sources_and_conflicts(web):
    login(web)
    alpha_id = re.search(r'href="/ipo/(\d+)">\s*<div class="card-head">\s*<h3>Fixture Alpha', web.get("/").text).group(1)
    page = web.get(f"/ipo/{alpha_id}").text
    assert "Sources disagree on: company_name" in page
    assert "https://www.nseindia.com/api/all-upcoming-issues?category=ipo" in page
    assert "₹240 – ₹252" in page and "₹14,868" in page          # lot 59 x 252, Indian grouping
    assert web.get("/ipo/9999").status_code == 404


def test_detail_shows_metrics_with_sources_and_conflicts(web, engine, config):
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        res = import_csv(s, "metrics", "company_name,board,metric,period,value,text,source_name,source_url\n"
                         "Fixture Past Co,SME,revenue_cr,FY2024,100,,Site A,https://a.example.invalid/x\n"
                         "Fixture Past Co,SME,revenue_cr,FY2024,150,,Site B,\n"
                         "Fixture Past Co,SME,pat_cr,FY2024,12,,Site A,\n"
                         "Fixture Past Co,SME,business,,,Makes fixtures,Site A,\n", config, now=NOW)
        assert res.errors == []
    login(web)
    pid = re.search(r'href="/ipo/(\d+)">[^<]*Fixture Past Co', web.get("/past").text).group(1)
    page = web.get(f"/ipo/{pid}").text
    assert "Financials and key facts" in page and "Makes fixtures" in page
    assert "https://a.example.invalid/x" in page and "Site B" in page
    rev = page[page.index("Revenue"):page.index("Revenue") + 1500]
    assert "sources disagree" in rev
    pat = page[page.index("Profit after tax"):page.index("Profit after tax") + 300]
    assert "sources disagree" not in pat


def test_past_page_shows_outcome(web):
    login(web)
    page = web.get("/past").text
    assert "Fixture Past Co" in page and "+20.00%" in page and "+24.00%" in page


def test_import_upload_needs_csrf(web):
    login(web)
    files = {"file": ("o.csv", b"company_name,board,listing_open_price\nFixture Past Co,SME,61\n", "text/csv")}
    assert web.post("/data/import", data={"kind": "outcomes"}, files=files).status_code == 403
    token = csrf(web.get("/data").text)
    r = web.post("/data/import", data={"kind": "outcomes", "csrf": token}, files=files)
    assert r.status_code == 200 and "1 updated" in r.text and "Saved." in r.text
    assert "+22.00%" in web.get("/past").text
    bad = {"file": ("x.csv", "x".encode("utf-16"), "text/csv")}
    assert web.post("/data/import", data={"kind": "gmp", "csrf": token}, files=bad).status_code == 400


def test_template_download(web):
    login(web)
    r = web.get("/data/templates/gmp_history.csv")
    assert r.status_code == 200 and r.text.startswith("company_name,board")
    assert web.get("/data/templates/..%2Fconfig.yaml").status_code == 404


def test_logout_needs_csrf_and_clears(web):
    login(web)
    assert web.post("/logout", data={}).status_code == 403
    r = web.post("/logout", data={"csrf": csrf(web.get("/").text)}, follow_redirects=False)
    assert r.status_code == 303 and "storage" in r.headers["clear-site-data"]
    assert web.get("/", follow_redirects=False).status_code == 303


def test_security_headers_and_robots(web):
    r = web.get("/login")
    assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "noindex" in r.headers["x-robots-tag"]
    assert web.get("/robots.txt").text.strip().endswith("Disallow: /")
    assert web.get("/docs").status_code == 404


def test_offline_assets_served(web):
    sw = web.get("/sw.js")
    assert sw.status_code == 200 and "/login" in sw.text and sw.headers["service-worker-allowed"] == "/"
    assert web.get("/manifest.webmanifest").json()["display"] == "standalone"


def test_number_formatting():
    from app.web.routes import fmt_band, fmt_num, fmt_pct, fmt_rs
    assert fmt_rs(14868) == "₹14,868" and fmt_rs(1234567.5) == "₹12,34,567.50" and fmt_rs(-5) == "−₹5"
    assert fmt_num(2) == "2.00" and fmt_num(1.2) == "1.20" and fmt_num(None) == "—"
    assert fmt_band(95, 95) == "₹95" and fmt_band(240, 252) == "₹240 – ₹252" and fmt_band(None, None) == "—"
    assert fmt_pct(-8.333) == "−8.33%" and fmt_pct(15.08) == "+15.08%"


def test_model_shows_on_status_past_and_detail(web, engine, config):
    from app.ml import baseline
    from .test_model import load
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        load(s, config)
        baseline.train(s, now=NOW)
        baseline.estimate_all(s, now=NOW)
    login(web)
    status = web.get("/status").text
    assert "Walk-forward backtest" in status and "in use" in status and "Average of the last 10 listings" in status
    past = web.get("/past").text
    assert "backtest estimate" in past
    home = web.get("/").text
    assert "Estimated listing gain" in home and ("confidence" in home or "Not estimated" in home)
