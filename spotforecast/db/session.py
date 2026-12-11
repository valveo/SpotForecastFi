"""Database connection helpers."""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import Engine, create_engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def database_url(env: dict[str, str] | None = None) -> str:
    env = {k: v for k, v in (os.environ if env is None else env).items() if v.strip()}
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


API_ROLE = "spotforecast_api"
# The only tables the API may change (the settings page saves them).
WRITABLE_TABLES = ("tariff_profiles", "dated_rates", "site_settings")
# Tables whose rows the API may also delete (a dated rate list is replaced as a whole).
DELETABLE_TABLES = ("dated_rates",)


def ensure_api_role(engine: Engine, password: str, role: str = API_ROLE) -> None:
    """Create or update the API's login role: read everything, write only the user's settings.

    SELECT on every current table, and by default on tables later migrations
    add; INSERT and UPDATE only on WRITABLE_TABLES (the settings page saves the
    price profile). Run as the schema owner after migrating; safe to repeat.
    """
    from psycopg import sql

    with engine.begin() as conn:
        raw = conn.connection.driver_connection
        exists = conn.exec_driver_sql("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).first()
        verb = "ALTER" if exists else "CREATE"
        db_name = conn.exec_driver_sql("SELECT current_database()").scalar()
        owner = conn.exec_driver_sql("SELECT current_user").scalar()
        ident = sql.Identifier(role)
        statements = [
            sql.SQL(verb + " ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                ident, sql.Literal(password)
            ),
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(db_name), ident),
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident),
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(ident),
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT SELECT ON TABLES TO {}"
            ).format(sql.Identifier(owner), ident),
        ]
        for table in WRITABLE_TABLES:
            statements.append(
                sql.SQL("GRANT INSERT, UPDATE ON {} TO {}").format(sql.Identifier(table), ident)
            )
            if table in DELETABLE_TABLES:
                statements.append(sql.SQL("GRANT DELETE ON {} TO {}").format(sql.Identifier(table), ident))
            has_id = conn.exec_driver_sql(
                "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = 'id'",
                (table,),
            ).first()
            seq = (
                has_id and conn.exec_driver_sql("SELECT pg_get_serial_sequence(%s, 'id')", (table,)).scalar()
            )
            if seq:
                statements.append(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(sql.SQL(seq), ident))
        with raw.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)
