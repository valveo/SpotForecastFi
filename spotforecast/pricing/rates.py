"""Dated rates: a value that applies from valid_from until the next row (VAT for now).

Prices are stored and computed VAT-exclusive; VAT is applied from these rows,
at the rate valid at each period's start, only where a price with VAT is wanted.
The same shape is meant for dated transfer fees or margins later.
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import Connection, text

VAT = "vat"
# Finnish VAT on electricity; valid_from is local midnight in Finland.
FI_VAT_DEFAULTS = (
    ("2013-01-01T00:00:00+02:00", 24.0, "General rate"),
    ("2022-12-01T00:00:00+02:00", 10.0, "Temporary cut for electricity, 1.12.2022-30.4.2023"),
    ("2023-05-01T00:00:00+03:00", 24.0, "General rate"),
    ("2024-09-01T00:00:00+03:00", 25.5, "General rate"),
)


class RateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid_from: datetime
    value: Annotated[float, Field(ge=0, lt=100, allow_inf_nan=False)]
    note: str | None = Field(default=None, max_length=200)

    @field_validator("valid_from")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("valid_from needs a timezone, e.g. 2024-09-01T00:00:00+03:00")
        return v


class RatesInput(BaseModel):
    """A whole list of rates for one component; it replaces the stored list."""

    model_config = ConfigDict(extra="forbid")

    rates: list[RateInput] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _unique(self) -> RatesInput:
        starts = [r.valid_from for r in self.rates]
        if len(set(starts)) != len(starts):
            raise ValueError("two rates start at the same time")
        return self


@dataclass(frozen=True)
class Rate:
    valid_from: datetime
    value: float
    note: str | None = None


class DatedRates:
    """Rates sorted by valid_from; each applies until the next one starts."""

    def __init__(self, rows: Sequence[Rate]):
        self.rows = sorted(rows, key=lambda r: r.valid_from)
        self._starts = [r.valid_from for r in self.rows]

    def at(self, ts: datetime) -> float | None:
        """The value in force at `ts`, or None before the first row."""
        i = bisect.bisect_right(self._starts, ts) - 1
        return None if i < 0 else self.rows[i].value

    def boundaries(self, start: datetime, end: datetime) -> list[datetime]:
        """Change times strictly inside (start, end)."""
        return [s for s in self._starts if start < s < end]

    def __bool__(self) -> bool:
        return bool(self.rows)


def vat_amount(net: float, rate: float, on_negative: bool = True) -> float:
    """VAT on a VAT-exclusive amount; with on_negative off a negative amount gets none."""
    if net < 0 and not on_negative:
        return 0.0
    return net * rate / 100


def with_vat(net: float, rate: float, on_negative: bool = True) -> float:
    return net + vat_amount(net, rate, on_negative)


def load(conn: Connection, component: str = VAT, area: str = "FI") -> DatedRates:
    rows = conn.execute(
        text(
            "SELECT valid_from, value, note FROM dated_rates WHERE component = :c AND area = :a "
            "ORDER BY valid_from"
        ),
        {"c": component, "a": area},
    )
    return DatedRates([Rate(r.valid_from, r.value, r.note) for r in rows])


def replace(
    conn: Connection, data: RatesInput, now: datetime, component: str = VAT, area: str = "FI"
) -> None:
    """Replace the whole list for one component and area (in the caller's transaction)."""
    conn.execute(
        text("DELETE FROM dated_rates WHERE component = :c AND area = :a"), {"c": component, "a": area}
    )
    conn.execute(
        text(
            "INSERT INTO dated_rates (component, area, valid_from, value, unit, note, updated_at) "
            "VALUES (:c, :a, :f, :v, :u, :n, :now)"
        ),
        [
            {
                "c": component,
                "a": area,
                "f": r.valid_from,
                "v": r.value,
                "u": "%" if component == VAT else "c/kWh",
                "n": r.note,
                "now": now,
            }
            for r in data.rates
        ],
    )


def default_vat_rows() -> list[Rate]:
    return [Rate(datetime.fromisoformat(t), v, n) for t, v, n in FI_VAT_DEFAULTS]
