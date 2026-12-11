import os

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from spotforecast.db.session import alembic_config

DB_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")

TABLES = (
    "generation_outage_periods, generation_outages, evaluation, price_forecasts, model_versions, input_forecasts, observations, "
    "market_prices, tariff_profiles, source_runs, site_settings"
)


@pytest.fixture(scope="session")
def migrated_engine():
    cfg = alembic_config(DB_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(DB_URL)
    yield engine
    engine.dispose()


@pytest.fixture
def db(migrated_engine):
    """An engine on a freshly emptied schema, for tests that commit."""
    with migrated_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    return migrated_engine
