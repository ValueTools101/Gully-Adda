import os
from datetime import date, datetime, timezone
from pathlib import Path

os.environ.setdefault("FAMILY_API_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("CONFIG_PATH", "/nonexistent.yaml")
os.environ.setdefault("FAMILY_WEB_PASSWORD", "family-test-pw")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-0123456789")
os.environ.setdefault("COOKIE_SECURE", "false")   # TestClient talks plain http

import pytest
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy import create_engine

from app.config import AppConfig, SourceConfig
from app.db import Base

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)   # 11:30 IST
TODAY = date(2026, 12, 18)


@pytest.fixture
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine):
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        yield s


@pytest.fixture
def config():
    return AppConfig(sources={
        "manual_csv": SourceConfig(enabled=True, priority=100),
        "nse": SourceConfig(enabled=False, priority=80),
    })
