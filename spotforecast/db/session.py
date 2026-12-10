"""Database connection helpers."""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import Engine, create_engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def database_url(env: dict[str, str] | None = None) -> str:
    env = dict(os.environ if env is None else env)
    url = env.get("DATABASE_URL", "").strip()
    if url:
        return url
    password = env.get("POSTGRES_PASSWORD", "").strip()
    if not password:
        raise RuntimeError("set DATABASE_URL or POSTGRES_PASSWORD")
    user = env.get("POSTGRES_USER", "spotforecast")
    host = env.get("POSTGRES_HOST", "db")
    db = env.get("POSTGRES_DB", "spotforecast")
    return f"postgresql+psycopg://{user}:{password}@{host}:5432/{db}"


def make_engine(url: str | None = None) -> Engine:
    return create_engine(url or database_url(), pool_pre_ping=True)


def alembic_config(url: str | None = None):
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    if url:
        os.environ["DATABASE_URL"] = url
    return cfg


def upgrade(revision: str = "head", url: str | None = None) -> None:
    from alembic import command

    command.upgrade(alembic_config(url), revision)


# PostgreSQL allows at most 65 535 bind parameters in one statement. A
# multi-row INSERT ... VALUES uses one per column per row, so bulk upserts are
# sent in batches well below that limit.
UPSERT_BATCH_ROWS = 1000


def batches(rows: list, size: int = UPSERT_BATCH_ROWS):
    for i in range(0, len(rows), size):
        yield rows[i : i + size]
