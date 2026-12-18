import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import DISCLAIMER
from app.api.main import app
from app.db import get_session
from app.services.discovery import run_discovery

from .conftest import NOW, TODAY
from .test_discovery import adapters

H = {"Authorization": "Bearer test-token"}


@pytest.fixture
def client(engine, config):
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        run_discovery(s, config, adapters=adapters(), now=NOW, today=TODAY)
    def override():
        with Session() as s:
            yield s
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_auth_required(client):
    assert client.get("/livez").status_code == 200
    assert client.get("/api/ipos").status_code == 401
    assert client.get("/api/ipos", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_list_has_disclaimer_and_filters(client):
    body = client.get("/api/ipos", headers=H).json()
    assert body["disclaimer"] == DISCLAIMER and body["count"] == 5
    sme = client.get("/api/ipos", params={"board": "SME"}, headers=H).json()["data"]
    assert {i["company_name"] for i in sme} == {"Fixture Beta Foods Ltd", "Fixture Delta Logistics Limited"}
    upcoming = client.get("/api/ipos", params={"status": ["UPCOMING", "OPEN"]}, headers=H).json()["data"]
    assert all(i["status"] in ("UPCOMING", "OPEN") for i in upcoming) and len(upcoming) == 4


def test_old_data_flagged_stale(client):
    # fixture data was fetched at NOW (18 Dec 06:00 UTC); real clock decides staleness
    items = client.get("/api/ipos", headers=H).json()["data"]
    assert all("stale" in i for i in items)


def test_detail_has_provenance_and_conflicts(client):
    ipos = client.get("/api/ipos", headers=H).json()["data"]
    alpha = next(i for i in ipos if "Alpha" in i["company_name"])
    d = client.get(f"/api/ipos/{alpha['id']}", headers=H).json()["data"]
    assert {p["source"] for p in d["provenance"]} == {"nse", "manual_csv"}
    assert "company_name" in d["conflicts"]
    assert client.get("/api/ipos/9999", headers=H).status_code == 404


def test_health_shows_each_source(client):
    jobs = client.get("/api/health", headers=H).json()["data"]["jobs"]
    assert {"ipo_discovery", "ipo_discovery:nse", "ipo_discovery:manual_csv"} <= set(jobs)
    assert jobs["ipo_discovery:nse"]["last_success"] is not None
