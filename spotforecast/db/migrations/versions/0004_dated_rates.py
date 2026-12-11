"""dated_rates (VAT now, later other price components) and site_settings

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-11 12:00:00

A dated rate applies from its valid_from until the next row of the same
component and area. Prices in the database stay VAT-exclusive; VAT is applied
from this table when a price with VAT is shown. Seeded with the Finnish VAT
rate for electricity (valid_from is local midnight in Finland):
24 % from 2013-01-01, 10 % from 2022-12-01 (temporary cut until 2023-04-30),
24 % from 2023-05-01 and 25.5 % from 2024-09-01.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FI_VAT = [
    ("2013-01-01T00:00:00+02:00", 24.0, "General rate"),
    ("2022-12-01T00:00:00+02:00", 10.0, "Temporary cut for electricity, 1.12.2022-30.4.2023"),
    ("2023-05-01T00:00:00+03:00", 24.0, "General rate"),
    ("2024-09-01T00:00:00+03:00", 25.5, "General rate"),
]


def upgrade() -> None:
    op.create_table(
        "dated_rates",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("component", sa.Text(), nullable=False),
        sa.Column("area", sa.Text(), nullable=False, server_default="FI"),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("value", sa.Double(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("component IN ('vat')", name=op.f("ck_dated_rates_component")),
        sa.CheckConstraint(
            "component <> 'vat' OR (value >= 0 AND value < 100)", name=op.f("ck_dated_rates_vat_range")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dated_rates")),
        sa.UniqueConstraint("component", "area", "valid_from", name="uq_dated_rates_key"),
    )
    op.create_table(
        "site_settings",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_site_settings")),
    )
    rates = sa.table(
        "dated_rates",
        sa.column("component", sa.Text),
        sa.column("area", sa.Text),
        sa.column("valid_from", sa.DateTime(timezone=True)),
        sa.column("value", sa.Double),
        sa.column("unit", sa.Text),
        sa.column("note", sa.Text),
    )
    from datetime import datetime

    op.bulk_insert(
        rates,
        [
            {
                "component": "vat",
                "area": "FI",
                "valid_from": datetime.fromisoformat(t),
                "value": v,
                "unit": "%",
                "note": n,
            }
            for t, v, n in FI_VAT
        ],
    )


def downgrade() -> None:
    op.drop_table("site_settings")
    op.drop_table("dated_rates")
