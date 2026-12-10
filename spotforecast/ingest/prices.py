"""Store day-ahead prices in market_prices (EUR/MWh, original resolution)."""

from __future__ import annotations

import hashlib

from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert

from spotforecast.collectors.entsoe import PriceResponse
from spotforecast.db.models import MarketPrice, SourceRun
from spotforecast.db.session import batches


def store_prices(
    conn: Connection, response: PriceResponse, source: str = "entsoe", dataset: str | None = None
) -> int:
    run_id = conn.execute(
        insert(SourceRun)
        .values(
            source=source,
            dataset=dataset or f"A44:{response.area}",
            retrieved_at=response.retrieved_at,
            available_at=response.retrieved_at,
            availability_basis="retrieved",
            status="ok",
            payload_sha256=hashlib.sha256(response.body).hexdigest(),
        )
        .on_conflict_do_nothing(constraint="uq_source_runs_fetch")
        .returning(SourceRun.id)
    ).scalar()
    if not response.points:
        return 0
    # The same interval twice in one statement would fail ON CONFLICT; keep the last.
    points = list({(p.area, p.valid_from, p.valid_to): p for p in response.points}.values())
    values = [
        {
            "area": p.area,
            "valid_from": p.valid_from,
            "valid_to": p.valid_to,
            "price_eur_mwh": p.price_eur_mwh,
            "received_at": response.retrieved_at,
            "source": source,
            "run_id": run_id,
        }
        for p in points
    ]
    for batch in batches(values):
        stmt = insert(MarketPrice).values(batch)
        # Confirmed prices should not change; if a source corrects one, keep the correction.
        stmt = stmt.on_conflict_do_update(
            constraint="uq_market_prices_key",
            set_={
                "price_eur_mwh": stmt.excluded.price_eur_mwh,
                "received_at": stmt.excluded.received_at,
                "run_id": stmt.excluded.run_id,
            },
            where=MarketPrice.price_eur_mwh.is_distinct_from(stmt.excluded.price_eur_mwh),
        )
        conn.execute(stmt)
    return len(points)
