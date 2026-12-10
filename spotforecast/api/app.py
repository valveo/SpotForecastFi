"""FastAPI application. Listens on localhost by default; only the price profile can be written.

Every price response carries units, timestamps, source or model version and a
state: confirmed, forecast, stale, degraded or unavailable.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import pandas as pd
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine

from spotforecast import __version__
from spotforecast.api import queries
from spotforecast.db.session import make_engine
from spotforecast.pricing import store
from spotforecast.pricing.tariff import ProfileHistory, TariffError, TariffInput, mean_transfer

STALE_AFTER = timedelta(hours=3)
PriceMode = Annotated[
    Literal["spot", "total"],
    Query(description="spot (default) or total: spot plus your price profile, with a breakdown"),
]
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


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def price_segments(items: list[dict], history: ProfileHistory | None = None) -> list[tuple]:
    """(start, end, c/kWh, is_forecast) pieces; in total mode split at transfer tariff boundaries."""
    segments = []
    for item in items:
        if item["price_eur_mwh"] is None:
            continue
        start, end, spot = _ts(item["start"]), _ts(item["end"]), item["price_eur_mwh"] / 10
        forecast = item["state"] != "confirmed"
        if history is None:
            segments.append((start, end, spot, forecast))
            continue
        profile = history.at(start)
        if profile is None or not profile.complete:
            continue
        for a, b, fee in profile.transfer_segments(start, end):
            segments.append((a, b, profile.gross(spot, fee), forecast))
    return segments


def cheapest_periods(
    timeline: list[dict], hours: int, count: int = 3, history: ProfileHistory | None = None
) -> list[dict]:
    """Cheapest contiguous windows of `hours`, weighted by time; non-overlapping, best first.

    With a price profile the comparison uses the total price with VAT, so a window that
    crosses a transfer tariff boundary is priced piece by piece.
    """
    segments = price_segments(timeline, history)
    if not segments:
        return []
    frame = pd.DataFrame(segments, columns=["start", "end", "price", "forecast"])
    frame["start"], frame["end"] = (
        pd.to_datetime(frame["start"], utc=True),
        pd.to_datetime(frame["end"], utc=True),
    )
    width = pd.Timedelta(hours=hours)
    candidates = []
    for start in frame["start"].drop_duplicates():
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
            "mean_price_eur_mwh": None if history is not None else m * 10,
            "mean_price_snt_kwh": m,
            "state": "forecast" if f else "confirmed",
        }
        for m, s, e, f in chosen
    ]


def add_totals(items: list[dict], history: ProfileHistory) -> None:
    """Attach the price breakdown (c/kWh) to every item; None where it cannot be computed."""
    for item in items:
        spot = item.get("price_snt_kwh")
        start, end = _ts(item["start"]), _ts(item["end"])
        profile = history.at(start)
        if spot is None or profile is None or not profile.complete:
            item["total"] = None
            continue
        transfer = mean_transfer(profile, start, end)
        breakdown = profile.breakdown(spot, transfer)
        for bound in ("low", "high"):
            value = item.get(f"{bound}_snt_kwh")
            breakdown[f"{bound}_gross"] = None if value is None else profile.gross(value, transfer)
        breakdown["profile_version"] = profile.version
        item["total"] = breakdown


def profile_info(history: ProfileHistory | None) -> dict | None:
    current = None if history is None else history.current
    if current is None:
        return None
    return {
        "id": current.id,
        "version": current.version,
        "complete": current.complete,
        "missing": current.missing,
    }


def profile_json(history: ProfileHistory) -> dict:
    current = history.current
    if current is None:
        return {"profile": None, "complete": False, "missing": ["profile"], "versions": 0}
    return {
        "profile": current.data.model_dump(mode="json", exclude={"valid_from"}),
        "id": current.id,
        "version": current.version,
        "valid_from": _iso(current.valid_from),
        "complete": current.complete,
        "missing": current.missing,
        "versions": len(history.versions),
        "unit": "c/kWh; vat_rate in %",
    }


def get_engine(request: Request) -> Engine:
    if request.app.state.engine is None:
        request.app.state.engine = make_engine()
    return request.app.state.engine


Db = Annotated[Engine, Depends(get_engine)]


def create_app(
    engine: Engine | None = None,
    clock=lambda: datetime.now(UTC),
    admin_token: str | None = None,
) -> FastAPI:
    """`admin_token` (default: ADMIN_TOKEN) allows PUT /api/v1/tariff-profile; unset, updates are off."""
    admin_token = admin_token if admin_token is not None else os.environ.get("ADMIN_TOKEN", "")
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

    def history_for(db: Engine, mode: str) -> ProfileHistory | None:
        if mode != "total":
            return None
        with db.connect() as conn:
            return store.load_history(conn)

    def unit(mode: str) -> str:
        if mode == "total":
            return "c/kWh; total includes your price profile (total_gross with VAT)"
        return "EUR/MWh and c/kWh, without tax"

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
        price_mode: PriceMode = "spot",
    ) -> dict:
        now = clock()
        start = start or now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        end = end or start + timedelta(days=3)
        if start.tzinfo is None or end.tzinfo is None:
            raise HTTPException(422, "start and end need a timezone, e.g. 2026-12-10T00:00:00Z")
        if end - start > timedelta(days=31):
            raise HTTPException(422, "at most 31 days per request")
        if price_mode == "total" and area != "FI":
            raise HTTPException(422, "price_mode=total is only for area FI")
        with db.connect() as conn:
            rows = queries.confirmed_prices(conn, area, start, end)
        items = [
            {
                "start": _iso(r["valid_from"]),
                "end": _iso(r["valid_to"]),
                "price_eur_mwh": r["price_eur_mwh"],
                "price_snt_kwh": _snt(r["price_eur_mwh"]),
                "source": r["source"],
            }
            for r in rows
        ]
        history = history_for(db, price_mode)
        if history is not None:
            add_totals(items, history)
        return {
            "area": area,
            "unit": unit(price_mode),
            "price_mode": price_mode,
            "tariff_profile": profile_info(history),
            "state": "confirmed",
            "prices": items,
        }

    @app.get("/api/v1/forecast")
    def forecast(
        db: Db, hours: Annotated[int, Query(ge=1, le=168)] = 72, price_mode: PriceMode = "spot"
    ) -> dict:
        now, start, end = window(hours)
        with db.connect() as conn:
            rows = queries.latest_forecast(conn, start, end)
        items = [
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
                # names add_totals reads
                "price_snt_kwh": _snt(r["p50"]),
                "low_snt_kwh": _snt(r["p10"]),
                "high_snt_kwh": _snt(r["p90"]),
            }
            for r in rows
        ]
        history = history_for(db, price_mode)
        if history is not None:
            add_totals(items, history)
        for item in items:
            for k in ("price_snt_kwh", "low_snt_kwh", "high_snt_kwh"):
                del item[k]
        return {
            "area": "FI",
            "unit": unit(price_mode),
            "price_mode": price_mode,
            "tariff_profile": profile_info(history),
            "resolution_minutes": 60,
            "forecast": items,
        }

    @app.get("/api/v1/timeline")
    def timeline(
        db: Db, hours: Annotated[int, Query(ge=1, le=168)] = 72, price_mode: PriceMode = "spot"
    ) -> dict:
        _, items = timeline_for(db, hours)
        history = history_for(db, price_mode)
        if history is not None:
            add_totals(items, history)
        return {
            "area": "FI",
            "unit": unit(price_mode),
            "price_mode": price_mode,
            "tariff_profile": profile_info(history),
            "timeline": items,
        }

    @app.get("/api/v1/cheap-periods")
    def cheap_periods(
        db: Db,
        hours: Annotated[int, Query(ge=1, le=24)] = 3,
        within: Annotated[int, Query(ge=1, le=168)] = 48,
        count: Annotated[int, Query(ge=1, le=10)] = 3,
        price_mode: PriceMode = "spot",
    ) -> dict:
        _, items = timeline_for(db, within)
        history = history_for(db, price_mode)
        return {
            "hours": hours,
            "within_hours": within,
            "price_mode": price_mode,
            "unit": unit(price_mode),
            "tariff_profile": profile_info(history),
            "periods": cheapest_periods(items, hours, count, history),
        }

    @app.get("/api/v1/ha/sensor")
    def ha_sensor(
        db: Db, hours: Annotated[int, Query(ge=1, le=72)] = 3, price_mode: PriceMode = "spot"
    ) -> dict:
        """Compact payload for a Home Assistant REST sensor (state = current price, c/kWh).

        With price_mode=total the prices are totals with VAT from your price profile.
        """
        now, items = timeline_for(db, 48)
        history = history_for(db, price_mode)
        if history is not None:
            add_totals(items, history)

        def price_of(item: dict) -> float | None:
            if history is None:
                return item["price_snt_kwh"]
            return None if item["total"] is None else item["total"]["total_gross"]

        current = next((i for i in items if _ts(i["start"]) <= now < _ts(i["end"])), None)
        cheapest = cheapest_periods(items, hours, 1, history)
        price = None if current is None else price_of(current)
        return {
            "state": None if price is None else round(price, 3),
            "unit_of_measurement": "c/kWh",
            "price_mode": price_mode,
            "price_state": None if current is None else current["state"],
            "next_hours": [
                {"start": i["start"], "price": price_of(i), "state": i["state"]}
                for i in items
                if _ts(i["start"]) >= now
            ][:48],
            "cheapest_start": cheapest[0]["start"] if cheapest else None,
            "cheapest_end": cheapest[0]["end"] if cheapest else None,
            "cheapest_mean": cheapest[0]["mean_price_snt_kwh"] if cheapest else None,
            "updated": _iso(now),
        }

    @app.get("/api/v1/tariff-profile")
    def get_tariff_profile(db: Db) -> dict:
        with db.connect() as conn:
            return profile_json(store.load_history(conn))

    @app.put("/api/v1/tariff-profile")
    def put_tariff_profile(
        db: Db,
        profile: Annotated[TariffInput, Body()],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Store a new version of the price profile. Needs `Authorization: Bearer <ADMIN_TOKEN>`."""
        if not admin_token:
            raise HTTPException(403, "profile updates are off: set ADMIN_TOKEN to enable them")
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(given.encode(), admin_token.encode()):
            raise HTTPException(401, "wrong or missing admin token", headers={"WWW-Authenticate": "Bearer"})
        try:
            with db.begin() as conn:
                store.save(conn, profile, clock())
        except TariffError as exc:
            raise HTTPException(422, str(exc)) from exc
        with db.connect() as conn:
            return profile_json(store.load_history(conn))

    if (WEB_DIR / "vendor").is_dir():
        app.mount("/vendor", StaticFiles(directory=WEB_DIR / "vendor"), name="vendor")

    def page(name: str) -> FileResponse:
        path = WEB_DIR / name
        if not path.exists():
            raise HTTPException(404)
        return FileResponse(path)

    @app.get("/", include_in_schema=False)
    def index():
        return page("index.html")

    @app.get("/settings", include_in_schema=False)
    def settings():
        return page("settings.html")

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(),
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("API_PORT", "8000")),
        proxy_headers=False,
    )
