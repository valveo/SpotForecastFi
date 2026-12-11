"""Database schema (PLAN.md section 7).

Rules that the schema enforces:
- Every timestamp is timezone aware and stored in UTC (timestamptz).
- Forecasts are never overwritten: each fetch is its own source_run and
  input_forecasts rows point to it.
- available_at is when the data could have been known; backtests use it,
  never the import time. retrieved_at is always the real fetch time.
- Prices stay in EUR/MWh without tax. Missing tariff values are NULL, not 0.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

TS = DateTime(timezone=True)
AVAILABILITY_BASES = ("published", "retrieved", "model_run_plus_delay", "documented_schedule")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _valid_period(name: str = "valid_period") -> CheckConstraint:
    return CheckConstraint("valid_to > valid_from", name=name)


class SourceRun(Base):
    """One fetch from one data source: the audit trail behind every row."""

    __tablename__ = "source_runs"
    __table_args__ = (
        UniqueConstraint("source", "dataset", "retrieved_at", "payload_sha256", name="uq_source_runs_fetch"),
        CheckConstraint(
            "availability_basis IN ('" + "','".join(AVAILABILITY_BASES) + "')", name="availability_basis"
        ),
        CheckConstraint("status IN ('ok','partial','failed')", name="status"),
        Index("ix_source_runs_source_dataset_available", "source", "dataset", "available_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    dataset: Mapped[str] = mapped_column(Text)
    retrieved_at: Mapped[datetime] = mapped_column(TS)
    issued_at: Mapped[datetime | None] = mapped_column(TS)
    available_at: Mapped[datetime] = mapped_column(TS)
    availability_basis: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    payload_sha256: Mapped[str | None] = mapped_column(Text)
    raw_path: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Observation(Base):
    """Realised values (actual production, consumption). Latest revision wins."""

    __tablename__ = "observations"
    __table_args__ = (
        UniqueConstraint("source", "metric", "area", "valid_from", "valid_to", name="uq_observations_key"),
        _valid_period(),
        Index("ix_observations_metric_area_from", "metric", "area", "valid_from"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    metric: Mapped[str] = mapped_column(Text)
    area: Mapped[str] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    value: Mapped[float | None] = mapped_column(Double)
    unit: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(TS)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("source_runs.id"))


class InputForecast(Base):
    """Every version of every input forecast (wind, solar, load, weather)."""

    __tablename__ = "input_forecasts"
    __table_args__ = (
        UniqueConstraint("run_id", "metric", "area", "valid_from", "valid_to", name="uq_input_forecasts_key"),
        _valid_period(),
        # Point-in-time lookups: latest version available before a decision time.
        Index("ix_input_forecasts_lookup", "metric", "area", "valid_from", "available_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("source_runs.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(Text)
    metric: Mapped[str] = mapped_column(Text)
    area: Mapped[str] = mapped_column(Text)
    issued_at: Mapped[datetime | None] = mapped_column(TS)
    retrieved_at: Mapped[datetime] = mapped_column(TS)
    available_at: Mapped[datetime] = mapped_column(TS)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    value: Mapped[float | None] = mapped_column(Double)
    unit: Mapped[str] = mapped_column(Text)


class MarketPrice(Base):
    """Confirmed day-ahead prices, EUR/MWh without tax, at original resolution."""

    __tablename__ = "market_prices"
    __table_args__ = (
        UniqueConstraint("area", "valid_from", "valid_to", "source", name="uq_market_prices_key"),
        _valid_period(),
        Index("ix_market_prices_area_from", "area", "valid_from"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    area: Mapped[str] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    price_eur_mwh: Mapped[float] = mapped_column(Double)
    published_at: Mapped[datetime | None] = mapped_column(TS)
    received_at: Mapped[datetime] = mapped_column(TS)
    source: Mapped[str] = mapped_column(Text)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("source_runs.id"))


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (
        CheckConstraint("origin IN ('release','local')", name="origin"),
        Index("uq_model_versions_single_active", "active", unique=True, postgresql_where=text("active")),
    )

    version: Mapped[str] = mapped_column(Text, primary_key=True)
    origin: Mapped[str] = mapped_column(Text)
    model_type: Mapped[str] = mapped_column(Text)
    training_cutoff: Mapped[datetime] = mapped_column(TS)
    feature_schema: Mapped[str] = mapped_column(Text)
    artifact_path: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    installed_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class PriceForecast(Base):
    __tablename__ = "price_forecasts"
    __table_args__ = (
        UniqueConstraint("model_version", "issued_at", "valid_from", name="uq_price_forecasts_key"),
        _valid_period(),
        CheckConstraint("status IN ('ok','degraded','unavailable')", name="status"),
        CheckConstraint("p_negative IS NULL OR p_negative BETWEEN 0 AND 1", name="p_negative_range"),
        CheckConstraint("p_high IS NULL OR p_high BETWEEN 0 AND 1", name="p_high_range"),
        Index("ix_price_forecasts_issued", "issued_at"),
        Index("ix_price_forecasts_valid_from", "valid_from"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model_version: Mapped[str] = mapped_column(ForeignKey("model_versions.version"))
    issued_at: Mapped[datetime] = mapped_column(TS)
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime] = mapped_column(TS)
    p10: Mapped[float | None] = mapped_column(Double)
    p50: Mapped[float | None] = mapped_column(Double)
    p90: Mapped[float | None] = mapped_column(Double)
    p_negative: Mapped[float | None] = mapped_column(Double)
    p_high: Mapped[float | None] = mapped_column(Double)
    status: Mapped[str] = mapped_column(Text, server_default=text("'ok'"))
    feature_run_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), server_default=text("'{}'"))


class Evaluation(Base):
    __tablename__ = "evaluation"
    __table_args__ = (
        UniqueConstraint("model_version", "issued_at", "valid_from", name="uq_evaluation_key"),
        Index("ix_evaluation_offset", "model_version", "delivery_day_offset"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model_version: Mapped[str] = mapped_column(ForeignKey("model_versions.version"))
    issued_at: Mapped[datetime] = mapped_column(TS)
    valid_from: Mapped[datetime] = mapped_column(TS)
    actual: Mapped[float] = mapped_column(Double)
    predicted_p50: Mapped[float | None] = mapped_column(Double)
    errors: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    delivery_day_offset: Mapped[int] = mapped_column(Integer)


class TariffProfile(Base):
    """User's own price components in c/kWh. NULL means not entered, not zero."""

    __tablename__ = "tariff_profiles"
    __table_args__ = (
        UniqueConstraint("profile_key", "version", name="uq_tariff_profiles_version"),
        CheckConstraint("vat_rate IS NULL OR (vat_rate >= 0 AND vat_rate < 100)", name="vat_rate_range"),
        CheckConstraint("valid_to IS NULL OR valid_to > valid_from", name="valid_period"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_key: Mapped[str] = mapped_column(Text, server_default=text("'default'"))
    version: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Text)
    margin_snt_kwh: Mapped[float | None] = mapped_column(Double)
    electricity_tax_snt_kwh: Mapped[float | None] = mapped_column(Double)
    transfer_default_snt_kwh: Mapped[float | None] = mapped_column(Double)
    transfer_rules: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    vat_rate: Mapped[float | None] = mapped_column(Double)
    input_vat_flags: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    valid_from: Mapped[datetime] = mapped_column(TS)
    valid_to: Mapped[datetime | None] = mapped_column(TS)
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class GenerationOutage(Base):
    """One revision of an ENTSO-E generation unit unavailability message (A80).

    Every revision is kept. For a decision time t, use the latest revision of
    each mrid with created_at <= t; a cancelled or withdrawn latest revision
    means the outage no longer applies.
    """

    __tablename__ = "generation_outages"
    __table_args__ = (
        UniqueConstraint("mrid", "revision", name="uq_generation_outages_revision"),
        CheckConstraint("status IN ('active','cancelled','withdrawn')", name="status"),
        Index("ix_generation_outages_area_created", "area", "created_at"),
        Index("ix_generation_outages_period", "outage_start", "outage_end"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    mrid: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TS)
    retrieved_at: Mapped[datetime] = mapped_column(TS)
    status: Mapped[str] = mapped_column(Text)
    business_type: Mapped[str | None] = mapped_column(Text)
    area: Mapped[str] = mapped_column(Text)
    psr_type: Mapped[str | None] = mapped_column(Text)
    unit_mrid: Mapped[str | None] = mapped_column(Text)
    unit_name: Mapped[str | None] = mapped_column(Text)
    nominal_mw: Mapped[float | None] = mapped_column(Double)
    outage_start: Mapped[datetime] = mapped_column(TS)
    outage_end: Mapped[datetime] = mapped_column(TS)
    reason: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("source_runs.id"))


class GenerationOutagePeriod(Base):
    """Available capacity during an outage revision, at its own resolution."""

    __tablename__ = "generation_outage_periods"
    __table_args__ = (_valid_period(),)

    outage_id: Mapped[int] = mapped_column(
        ForeignKey("generation_outages.id", ondelete="CASCADE"), primary_key=True
    )
    valid_from: Mapped[datetime] = mapped_column(TS, primary_key=True)
    valid_to: Mapped[datetime] = mapped_column(TS)
    available_mw: Mapped[float] = mapped_column(Double)


class DatedRate(Base):
    """A rate that applies from valid_from until the next row of the same component and area.

    Only VAT for now (component 'vat', unit '%'); the same shape fits later
    dated transfer fees or margins.
    """

    __tablename__ = "dated_rates"
    __table_args__ = (
        CheckConstraint("component IN ('vat')", name="component"),
        CheckConstraint("component <> 'vat' OR (value >= 0 AND value < 100)", name="vat_range"),
        UniqueConstraint("component", "area", "valid_from", name="uq_dated_rates_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    component: Mapped[str] = mapped_column(Text)
    area: Mapped[str] = mapped_column(Text, server_default=text("'FI'"))
    valid_from: Mapped[datetime] = mapped_column(TS)
    value: Mapped[float] = mapped_column(Double)
    unit: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class SiteSetting(Base):
    """Installation-wide settings the user can change in the web UI (key -> JSON value)."""

    __tablename__ = "site_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
