"""The Alembic migrations must produce exactly the schema the models define."""
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from pathlib import Path

from app.db import Base, make_engine


def test_migrations_match_models(tmp_path):
    url = f"sqlite:///{tmp_path/'m.db'}"
    root = Path(__file__).parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.attributes["url"] = url
    command.upgrade(cfg, "head")
    with make_engine(url).connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"render_as_batch": True}), Base.metadata)
    assert diff == []
    command.downgrade(cfg, "base")
