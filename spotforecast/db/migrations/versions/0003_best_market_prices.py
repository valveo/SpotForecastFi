"""best_market_prices view: one source per area and day

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10 16:40:00

Several sources can store the same prices (ENTSO-E primary, Elering as fallback).
The view keeps, for each area and UTC day, only the rows of the most preferred
source that has data for that day, so a day never mixes resolutions or sources.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE VIEW best_market_prices AS
        SELECT id, area, valid_from, valid_to, price_eur_mwh, published_at, received_at, source, run_id
        FROM (
            SELECT m.*,
                   rank() OVER (
                       PARTITION BY m.area, date_trunc('day', m.valid_from, 'UTC')
                       ORDER BY CASE m.source WHEN 'entsoe' THEN 0 WHEN 'elering' THEN 1 ELSE 2 END
                   ) AS source_rank
            FROM market_prices m
        ) ranked
        WHERE source_rank = 1
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW best_market_prices")
