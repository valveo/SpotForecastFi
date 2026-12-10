"""FastAPI application. Read-only; listens on localhost by default.

Every price response carries units, timestamps, source or model version and a
state: confirmed, forecast, stale, degraded or unavailable.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine

from spotforecast import __version__
from spotforecast.api import queries
from spotforecast.db.session import make_engine

STALE_AFTER = timedelta(hours=3)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _snt(eur_mwh: float | None) -> float | None:
    return None if eur_mwh is None else eur_mwh / 10


def _iso(ts: datetime | None) -> str | None:
    return None if ts is None else ts.astimezone(UTC).isoformat()


def forecast_state(row: dict, now: datetime) -> str:
    if row["p50"] is None or row["status"] == "unavailable":
        return "unavailable"
    if now - row["issued_at"] > STALE_AFTER:
        return "stale"
    return "degraded" if row["status"] == "degraded" else "forecast"


def build_timeline(confirmed: list[dict], forecast: list[dict], now: datetime) -> list[dict]:
    """Confirmed prices at their own resolution; forecast hours only where nothing is confirmed."""
    items = [
        {
            "start": _iso(r["valid_from"]),
            "end": _iso(r["valid_to"]),
            "price_eur_mwh": r["price_eur_mwh"],
            "price_snt_kwh": _snt(r["price_eur_mwh"]),
            "low_snt_kwh": None,
            "high_snt_kwh": None,
            "state": "confirmed",
            "source": r["source"],
        }
        for r in confirmed
    ]
    covered_until = max((r["valid_to"] for r in confirmed), default=None)
    for r in forecast:
        if covered_until is not None and r["valid_from"] < covered_until:
            continue
        items.append(
            {
                "start": _iso(r["valid_from"]),
                "end": _iso(r["valid_to"]),
                "price_eur_mwh": r["p50"],
                "price_snt_kwh": _snt(r["p50"]),
                "low_snt_kwh": _snt(r["p10"]),
                "high_snt_kwh": _snt(r["p90"]),
                "state": forecast_state(r, now),
                "model_version": r["model_version"],
                "issued_at": _iso(r["issued_at"]),
            }
        )
    return items


def cheapest_periods(timeline: list[dict], hours: int, count: int = 3) -> list[dict]:
    """Cheapest contiguous windows of `hours`, weighted by time; non-overlapping, best first."""
    rows = [r for r in timeline if r["price_eur_mwh"] is not None]
    if not rows:
        return []
    frame = pd.DataFrame(
        {
            "start": pd.to_datetime([r["start"] for r in rows]),
            "end": pd.to_datetime([r["end"] for r in rows]),
            "price": [r["price_eur_mwh"] for r in rows],
            "forecast": [r["state"] != "confirmed" for r in rows],
        }
    )
    width = pd.Timedelta(hours=hours)
    candidates = []
    for start in frame["start"]:
        end = start + width
        part = frame[(frame["start"] < end) & (frame["end"] > start)]
        covered = (part["end"].clip(upper=end) - part["start"].clip(lower=start)).dt.total_seconds()
        if covered.sum() < width.total_seconds() - 1:
            continue
        mean = float((covered * part["price"]).sum() / covered.sum())
        candidates.append((mean, start, end, bool(part["forecast"].any())))
    chosen: list[tuple] = []
    for c in sorted(candidates, key=lambda c: (c[0], c[1])):
        if all(c[2] <= o[1] or c[1] >= o[2] for o in chosen):
            chosen.append(c)
        if len(chosen) == count:
            break
    return [
        {
            "start": _iso(s.to_pydatetime()),
            "end": _iso(e.to_pydatetime()),
            "mean_price_eur_mwh": m,
            "mean_price_snt_kwh": m / 10,
            "state": "forecast" if f else "confirmed",
        }
        for m, s, e, f in chosen
    ]


def get_engine(request: Request) -> Engine:
    if request.app.state.engine is None:
        request.app.state.engine = make_engine()
    return request.app.state.engine


Db = Annotated[Engine, Depends(get_engine)]


def create_app(engine: Engine | None = None, clock=lambda: datetime.now(UTC)) -> FastAPI:
    app = FastAPI(
        title="SpotForecastFi",
        version=__version__,
        description="Day-ahead spot price forecasts for the Finnish bidding zone. Prices without tax.",
    )
    app.state.engine = engine

    def window(hours: int) -> tuple[datetime, datetime, datetime]:
        now = clock()
        start = now.replace(minute=0, second=0, microsecond=0)
        return now, start, start + timedelta(hours=hours)

    def timeline_for(db: Engine, hours: int) -> tuple[datetime, list[dict]]:
        now, start, end = window(hours)
        with db.connect() as conn:
            confirmed = queries.confirmed_prices(conn, "FI", start, end)
            forecast = queries.latest_forecast(conn, start, end)
        return now, build_timeline(confirmed, forecast, now)

    @app.get("/health")
    def health(db: Db) -> dict:
        now = clock()
        try:
            with db.connect() as conn:
                info = queries.health(conn)
        except Exception as exc:  # report, do not crash the health endpoint
            raise HTTPException(503, f"database unavailable: {exc.__class__.__name__}") from exc
        issued = info["forecast_issued_at"]
        prices_until = info["prices_until"]
        fresh = issued is not None and now - issued <= STALE_AFTER
        fresh = fresh and prices_until is not None and prices_until > now
        return {
            "status": "ok" if fresh else "degraded",
            "version": __version__,
            "now": _iso(now),
            "active_model": info["active_model"],
            "forecast_issued_at": _iso(issued),
            "prices_until": _iso(prices_until),
            "prices_received_at": _iso(info["prices_received_at"]),
            "weather_available_at": _iso(info["weather_at"]),
            "fingrid_retrieved_at": _iso(info["fingrid_at"]),
        }

    @app.get("/api/v1/prices")
    def prices(
        db: Db,
        start: datetime | None = None,
        end: datetime | None = None,
        area: Annotated[str, Query(pattern="^(FI|SE1|SE3|EE)$")] = "FI",
    ) -> dict:
        now = clock()
        start = start or now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        end = end or start + timedelta(days=3)
        if start.tzinfo is None or end.tzinfo is None:
            raise HTTPException(422, "start and end need a timezone, e.g. 2026-12-10T00:00:00Z")
        if end - start > timedelta(days=31):
            raise HTTPException(422, "at most 31 days per request")
        with db.connect() as conn:
            rows = queries.confirmed_prices(conn, area, start, end)
        return {
            "area": area,
            "unit": "EUR/MWh and c/kWh, without tax",
            "state": "confirmed",
            "prices": [
                {
                    "start": _iso(r["valid_from"]),
                    "end": _iso(r["valid_to"]),
                    "price_eur_mwh": r["price_eur_mwh"],
                    "price_snt_kwh": _snt(r["price_eur_mwh"]),
                    "source": r["source"],
                }
                for r in rows
            ],
        }

    @app.get("/api/v1/forecast")
    def forecast(db: Db, hours: Annotated[int, Query(ge=1, le=168)] = 72) -> dict:
        now, start, end = window(hours)
        with db.connect() as conn:
            rows = queries.latest_forecast(conn, start, end)
        return {
            "area": "FI",
            "unit": "EUR/MWh and c/kWh, without tax",
            "resolution_minutes": 60,
            "forecast": [
                {
                    "start": _iso(r["valid_from"]),
                    "end": _iso(r["valid_to"]),
                    "p10_snt_kwh": _snt(r["p10"]),
                    "p50_snt_kwh": _snt(r["p50"]),
                    "p90_snt_kwh": _snt(r["p90"]),
                    "p50_eur_mwh": r["p50"],
                    "p_negative": r["p_negative"],
                    "p_high": r["p_high"],
                    "state": forecast_state(r, now),
                    "model_version": r["model_version"],
                    "issued_at": _iso(r["issued_at"]),
                }
                for r in rows
            ],
        }

    @app.get("/api/v1/timeline")
    def timeline(db: Db, hours: Annotated[int, Query(ge=1, le=168)] = 72) -> dict:
        _, items = timeline_for(db, hours)
        return {"area": "FI", "unit": "EUR/MWh and c/kWh, without tax", "timeline": items}

    @app.get("/api/v1/cheap-periods")
    def cheap_periods(
        db: Db,
        hours: Annotated[int, Query(ge=1, le=24)] = 3,
        within: Annotated[int, Query(ge=1, le=168)] = 48,
        count: Annotated[int, Query(ge=1, le=10)] = 3,
    ) -> dict:
        _, items = timeline_for(db, within)
        return {"hours": hours, "within_hours": within, "periods": cheapest_periods(items, hours, count)}

    @app.get("/api/v1/ha/sensor")
    def ha_sensor(db: Db, hours: Annotated[int, Query(ge=1, le=72)] = 3) -> dict:
        """Compact payload for a Home Assistant REST sensor (state = current price, c/kWh)."""
        now, items = timeline_for(db, 48)
        current = next((i for i in items if pd.Timestamp(i["start"]) <= now < pd.Timestamp(i["end"])), None)
        cheapest = cheapest_periods(items, hours, 1)
        price = current and current["price_snt_kwh"]
        price = None if price is None else round(price, 3)
        return {
            "state": price,
            "unit_of_measurement": "c/kWh",
            "price_state": None if current is None else current["state"],
            "next_hours": [
                {"start": i["start"], "price": i["price_snt_kwh"], "state": i["state"]}
                for i in items
                if pd.Timestamp(i["start"]) >= now
            ][:48],
            "cheapest_start": cheapest[0]["start"] if cheapest else None,
            "cheapest_end": cheapest[0]["end"] if cheapest else None,
            "cheapest_mean": cheapest[0]["mean_price_snt_kwh"] if cheapest else None,
            "updated": _iso(now),
        }

    if (WEB_DIR / "vendor").is_dir():
        app.mount("/vendor", StaticFiles(directory=WEB_DIR / "vendor"), name="vendor")

    @app.get("/", include_in_schema=False)
    def index():
        page = WEB_DIR / "index.html"
        if not page.exists():
            raise HTTPException(404)
        return FileResponse(page)

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(),
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("API_PORT", "8000")),
        proxy_headers=False,
    )
