"""FastAPI application. Listens on localhost by default; only the price profile can be written.

Every price response carries units, timestamps, source or model version and a
state: confirmed, forecast, stale, degraded or unavailable.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

import pandas as pd
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine

from spotforecast import __version__
from spotforecast.api import accuracy, queries
from spotforecast.db.session import make_engine
from spotforecast.features.outages import unavailable_capacity
from spotforecast.pricing import rates, store
from spotforecast.pricing import settings as site_settings
from spotforecast.pricing.tariff import ProfileHistory, TariffError, TariffInput, mean_transfer

STALE_AFTER = timedelta(hours=3)
PriceMode = Annotated[
    Literal["spot", "total"],
    Query(description="spot (default) or total: spot plus your price profile, with a breakdown"),
]
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
UI_DIR = WEB_DIR / "ui"  # the built Vue app: frontend/, npm run build (not in Git)

# Fingrid metric -> field in /api/v1/production/forecast (MW, hourly means).
PRODUCTION_FORECASTS = {
    "wind_power_forecast": "wind_forecast",
    "solar_power_forecast": "solar_forecast",
    "consumption_forecast": "consumption_forecast",
}
PRODUCTION_OBSERVATIONS = {"wind_power": "wind_actual", "consumption": "consumption_actual"}
PRODUCTION_FIELDS = (*PRODUCTION_FORECASTS.values(), *PRODUCTION_OBSERVATIONS.values())
OUTAGE_TYPES = {"A53": "planned", "A54": "forced"}
PSR_TYPES = {"B14": "nuclear", "B12": "hydro", "B19": "wind", "B16": "solar", "B01": "biomass"}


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


def day_ahead_items(forecasts: list[dict], confirmed: list[dict]) -> list[dict]:
    """The lead-1 forecast (the newest run before the day-ahead auction) for confirmed hours.

    This is the forecast a user saw when deciding, so it can be drawn over the confirmed
    price to show how well it held. Hourly; only hours some confirmed price covers.
    """
    if not confirmed:
        return []
    periods = sorted((r["valid_from"], r["valid_to"]) for r in confirmed)

    def overlaps(h_start: datetime, h_end: datetime) -> bool:
        # A gap in the confirmed prices gets no overlay: only hours a confirmed period touches.
        return any(s < h_end and e > h_start for s, e in periods)

    items = []
    for r in sorted(forecasts, key=lambda f: f["valid_from"]):
        if r["lead_days"] != 1 or not overlaps(r["valid_from"], r["valid_from"] + timedelta(hours=1)):
            continue
        items.append(
            {
                "start": _iso(r["valid_from"]),
                "end": _iso(r["valid_from"] + timedelta(hours=1)),
                "price_eur_mwh": r["p50"],
                "price_snt_kwh": _snt(r["p50"]),
                "low_snt_kwh": _snt(r["p10"]),
                "high_snt_kwh": _snt(r["p90"]),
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
        for a, b, fee in profile.transfer_segments(start, end, history.vat):
            rate = history.vat.at(a)
            if rate is None:
                continue
            segments.append((a, b, profile.gross(spot, fee, rate, history.vat_on_negative), forecast))
    return segments


def cheapest_periods(
    timeline: list[dict],
    hours: int,
    count: int = 3,
    history: ProfileHistory | None = None,
    not_before: datetime | None = None,
) -> list[dict]:
    """Cheapest contiguous windows of `hours`, weighted by time; non-overlapping, best first.

    With a price profile the comparison uses the total price with VAT, so a window that
    crosses a transfer tariff boundary is priced piece by piece. With `not_before` (now),
    a window may not start before it: the interval running now stays in the timeline but
    is never a start, so a consumer can always use the whole window at its price.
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
    earliest = None if not_before is None else pd.Timestamp(not_before)
    candidates = []
    for start in frame["start"].drop_duplicates():
        if earliest is not None and start < earliest:
            continue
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
        rate = history.vat.at(start)
        if rate is None:  # before the first VAT row
            item["total"] = None
            continue
        transfer = mean_transfer(profile, start, end, history.vat)
        breakdown = profile.breakdown(spot, transfer, rate, history.vat_on_negative)
        for bound in ("low", "high"):
            value = item.get(f"{bound}_snt_kwh")
            breakdown[f"{bound}_gross"] = (
                None if value is None else profile.gross(value, transfer, rate, history.vat_on_negative)
            )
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


def hourly_means(rows: list[dict], fields: dict[str, str]) -> dict[datetime, dict]:
    """{hour: {field: time-weighted mean}} from values at any resolution up to an hour."""
    if not rows:
        return {}
    frame = pd.DataFrame(rows)
    frame = frame[frame["value"].notna()]
    if frame.empty:
        return {}
    frame["valid_from"] = pd.to_datetime(frame["valid_from"], utc=True)
    frame["valid_to"] = pd.to_datetime(frame["valid_to"], utc=True)
    frame["hour"] = frame["valid_from"].dt.floor("h")
    frame["w"] = (frame["valid_to"] - frame["valid_from"]).dt.total_seconds()
    frame["wv"] = frame["w"] * frame["value"]
    grouped = frame.groupby(["hour", "metric"])[["wv", "w"]].sum()
    out: dict[datetime, dict] = {}
    for (hour, metric), r in grouped.iterrows():
        if r["w"] > 0:
            out.setdefault(hour.to_pydatetime(), {})[fields[metric]] = round(float(r["wv"] / r["w"]), 1)
    return out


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

    def timeline_for(
        db: Engine, hours: int, past_hours: int = 0, day_ahead: list[dict] | None = None
    ) -> tuple[datetime, list[dict]]:
        """Confirmed prices and newest forecasts; with `day_ahead` (a list to fill) also the
        lead-1 forecast for the confirmed hours."""
        now, start, end = window(hours)
        start -= timedelta(hours=past_hours)
        with db.connect() as conn:
            confirmed = queries.confirmed_prices(conn, "FI", start, end)
            forecast = queries.latest_forecast(conn, start, end)
            if day_ahead is not None:
                day_ahead.extend(day_ahead_items(queries.lead_forecasts(conn, start, end), confirmed))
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
        db: Db,
        hours: Annotated[int, Query(ge=1, le=168)] = 72,
        price_mode: PriceMode = "spot",
        past_hours: Annotated[int, Query(ge=0, le=48, description="also this many hours before now")] = 0,
        day_ahead: Annotated[
            bool,
            Query(
                description="add `day_ahead_forecast`: for confirmed hours, the forecast available "
                "before the day-ahead auction (lead 1), to compare with the confirmed price"
            ),
        ] = False,
    ) -> dict:
        earlier: list[dict] | None = [] if day_ahead else None
        _, items = timeline_for(db, hours, past_hours, earlier)
        history = history_for(db, price_mode)
        if history is not None:
            add_totals(items, history)
            if earlier:
                add_totals(earlier, history)
        body = {
            "area": "FI",
            "unit": unit(price_mode),
            "price_mode": price_mode,
            "tariff_profile": profile_info(history),
            "timeline": items,
        }
        if earlier is not None:
            body["day_ahead_forecast"] = earlier
        return body

    @app.get("/api/v1/cheap-periods")
    def cheap_periods(
        db: Db,
        hours: Annotated[int, Query(ge=1, le=24)] = 3,
        within: Annotated[int, Query(ge=1, le=168)] = 48,
        count: Annotated[int, Query(ge=1, le=10)] = 3,
        price_mode: PriceMode = "spot",
    ) -> dict:
        now, items = timeline_for(db, within)
        history = history_for(db, price_mode)
        return {
            "hours": hours,
            "within_hours": within,
            "price_mode": price_mode,
            "unit": unit(price_mode),
            "tariff_profile": profile_info(history),
            "periods": cheapest_periods(items, hours, count, history, not_before=now),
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
        cheapest = cheapest_periods(items, hours, 1, history, not_before=now)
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

    @app.get("/api/v1/metrics")
    def metrics(
        db: Db,
        days: Annotated[int, Query(ge=1, le=90)] = 30,
        cheapest_hours: Annotated[int, Query(ge=1, le=12)] = 3,
    ) -> dict:
        """Realised accuracy of stored forecasts against confirmed prices (spot, c/kWh).

        Counts only forecasts available before the day-ahead auction, per lead day 1-3, with
        the same hour a week earlier as the naive reference (`naive_mae`).
        """
        now = clock()
        end = now.replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=days)
        with db.connect() as conn:
            actuals = queries.hourly_actuals(conn, "FI", start - timedelta(days=7), end)
            forecasts = queries.lead_forecasts(conn, start, end)
            tz = site_settings.load(conn).timezone
        return {"days": days, "since": _iso(start), "until": _iso(end), "timezone": tz} | accuracy.summarise(
            actuals, forecasts, start, cheapest_hours, tz=tz
        )

    @app.get("/api/v1/production/forecast")
    def production(
        db: Db,
        hours: Annotated[int, Query(ge=1, le=168)] = 72,
        past_hours: Annotated[int, Query(ge=0, le=168)] = 24,
    ) -> dict:
        """Fingrid wind, solar and consumption forecasts (newest version) and realised values,
        plus unavailable nuclear capacity known now. Hourly means, MW."""
        now, start, end = window(hours)
        start = start - timedelta(hours=past_hours)
        with db.connect() as conn:
            fc = queries.latest_inputs(conn, "fingrid", list(PRODUCTION_FORECASTS), "FI", start, end)
            obs = queries.observations(conn, "fingrid", list(PRODUCTION_OBSERVATIONS), "FI", start, end)
            nuclear = unavailable_capacity(conn, now, start, end)
        values = hourly_means(fc, PRODUCTION_FORECASTS)
        for hour, extra in hourly_means(obs, PRODUCTION_OBSERVATIONS).items():
            values.setdefault(hour, {}).update(extra)
        nuclear_by_hour = {h: mw for h, mw in nuclear}
        items = []
        hour = start
        while hour < end:
            v = values.get(hour, {})
            wind, solar, load = (v.get(k) for k in PRODUCTION_FORECASTS.values())
            items.append(
                {
                    "start": _iso(hour),
                    "end": _iso(hour + timedelta(hours=1)),
                    **{f: v.get(f) for f in PRODUCTION_FIELDS},
                    # Consumption left for other generation and imports: the main price driver.
                    "net_load_forecast": None
                    if load is None or wind is None
                    else round(load - wind - (solar or 0.0), 1),
                    "nuclear_unavailable": nuclear_by_hour.get(hour),
                }
            )
            hour += timedelta(hours=1)
        return {
            "area": "FI",
            "unit": "MW",
            "now": _iso(now),
            "source": "Fingrid open data (forecasts 245/248/166, realised 75/124); outages ENTSO-E",
            "production": items,
        }

    @app.get("/api/v1/outages")
    def outages(db: Db, days: Annotated[int, Query(ge=1, le=60)] = 14) -> dict:
        """Generation unavailability messages (ENTSO-E A80) for FI that apply now or within `days`."""
        now = clock()
        with db.connect() as conn:
            rows = queries.outages(conn, "FI", now, now, now + timedelta(days=days))
        return {
            "area": "FI",
            "unit": "MW",
            "now": _iso(now),
            "outages": [
                {
                    "unit_name": r["unit_name"],
                    "type": PSR_TYPES.get(r["psr_type"], r["psr_type"]),
                    "kind": OUTAGE_TYPES.get(r["business_type"], r["business_type"]),
                    "start": _iso(r["outage_start"]),
                    "end": _iso(r["outage_end"]),
                    "nominal_mw": r["nominal_mw"],
                    "min_available_mw": r["min_available_mw"],
                    "unavailable_mw": None
                    if r["nominal_mw"] is None or r["min_available_mw"] is None
                    else max(r["nominal_mw"] - r["min_available_mw"], 0.0),
                    "ongoing": r["outage_start"] <= now,
                    "reason": r["reason"],
                    "revision": r["revision"],
                    "published_at": _iso(r["created_at"]),
                }
                for r in rows
            ],
        }

    @app.get("/api/v1/status")
    def status(db: Db) -> dict:
        """Data sources, price coverage, installed models and recent forecast runs."""
        now = clock()
        with db.connect() as conn:
            sources = queries.source_status(conn, now - timedelta(hours=24))
            coverage = queries.price_coverage(conn)
            installed = queries.models(conn, site_settings.load(conn).timezone)
            runs = queries.forecast_runs(conn, now - timedelta(hours=48))
        return {
            "now": _iso(now),
            "version": __version__,
            "sources": [
                {
                    "source": r["source"],
                    "last_status": r["last_status"],
                    "last_attempt": _iso(r["last_attempt"]),
                    "last_ok": _iso(r["last_ok"]),
                    "last_available": _iso(r["last_available"]),
                    "runs_24h": r["runs_recent"],
                    "failed_24h": r["failed_recent"],
                }
                for r in sources
            ],
            "prices": [
                {k: _iso(v) if isinstance(v, datetime) else v for k, v in r.items()} for r in coverage
            ],
            "models": [
                {
                    k: _iso(v) if isinstance(v, datetime) else v
                    for k, v in r.items()
                    if k not in ("artifact_path", "lead_days")
                }
                | {
                    # Directory name only: the full path is an internal detail.
                    "name": PurePosixPath(r["artifact_path"]).name or None,
                    "accepted_offsets": (r.get("metrics") or {}).get("accepted_offsets"),
                    "validation_coverage": (r.get("metrics") or {}).get("validation_coverage"),
                    # Lead days this model forecast in the latest run (per-lead-day choice).
                    "serves_lead_days": sorted(d for d in (r["lead_days"] or []) if d > 0),
                }
                for r in installed
            ],
            "forecast_runs": [
                {k: _iso(v) if isinstance(v, datetime) else v for k, v in r.items()} for r in runs
            ],
        }

    @app.get("/api/v1/tariff-profile")
    def get_tariff_profile(db: Db) -> dict:
        with db.connect() as conn:
            return profile_json(store.load_history(conn))

    def require_admin(authorization: str | None) -> None:
        if not admin_token:
            raise HTTPException(403, "saving settings is off: set ADMIN_TOKEN to enable it")
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(given.encode(), admin_token.encode()):
            raise HTTPException(401, "wrong or missing admin token", headers={"WWW-Authenticate": "Bearer"})

    def vat_json(db: Engine) -> dict:
        with db.connect() as conn:
            table = rates.load(conn)
            site = site_settings.load(conn)
        return {
            "component": "vat",
            "area": "FI",
            "unit": "%",
            "vat_on_negative": site.vat_on_negative,
            "description": "Each rate applies from valid_from until the next one; prices in the API are "
            "VAT-exclusive, apply VAT with the rate in force at each period's start.",
            "rates": [
                {"valid_from": _iso(r.valid_from), "value": r.value, "note": r.note} for r in table.rows
            ],
        }

    @app.get("/api/v1/rates/vat")
    def get_vat_rates(db: Db) -> dict:
        """Dated VAT rates (%) and whether VAT also applies to negative prices."""
        return vat_json(db)

    @app.put("/api/v1/rates/vat")
    def put_vat_rates(
        db: Db,
        body: Annotated[rates.RatesInput, Body()],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Replace the VAT rate list. Needs `Authorization: Bearer <ADMIN_TOKEN>`."""
        require_admin(authorization)
        with db.begin() as conn:
            rates.replace(conn, body, clock())
        return vat_json(db)

    @app.get("/api/v1/settings")
    def get_settings(db: Db) -> dict:
        """Installation settings: time zone for days and display, VAT on negative prices."""
        with db.connect() as conn:
            return site_settings.load(conn).model_dump()

    @app.put("/api/v1/settings")
    def put_settings(
        db: Db,
        body: Annotated[site_settings.SiteSettings, Body()],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Save the installation settings. Needs `Authorization: Bearer <ADMIN_TOKEN>`."""
        require_admin(authorization)
        with db.begin() as conn:
            site_settings.save(conn, body, clock())
        with db.connect() as conn:
            return site_settings.load(conn).model_dump()

    @app.put("/api/v1/tariff-profile")
    def put_tariff_profile(
        db: Db,
        profile: Annotated[TariffInput, Body()],
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Store a new version of the price profile. Needs `Authorization: Bearer <ADMIN_TOKEN>`.

        VAT is not part of the profile: see /api/v1/rates/vat (`vat_rate` is ignored).
        """
        require_admin(authorization)
        try:
            with db.begin() as conn:
                store.save(conn, profile, clock())
        except TariffError as exc:
            raise HTTPException(422, str(exc)) from exc
        with db.connect() as conn:
            return profile_json(store.load_history(conn))

    # The web UI: a single-page app with hash routes (#/accuracy ...), so it also
    # works behind a proxy under a sub-path. Assets have content hashes in their names.
    if (UI_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=UI_DIR / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index():
        path = UI_DIR / "index.html"
        if not path.exists():
            return HTMLResponse(
                "<h1>SpotForecastFi</h1><p>The web UI is not built. Run <code>npm ci && npm run build</code> "
                "in <code>frontend/</code>, or use the Docker image. The API docs are at "
                '<a href="docs">docs</a>.</p>',
                status_code=503,
            )
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.get("/settings", include_in_schema=False)
    def settings():
        return RedirectResponse("./#/settings")

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        create_app(),
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("API_PORT", "8000")),
        proxy_headers=False,
    )
