"""The user's own price profile: retail margin, transfer fee and electricity tax.

All inputs are c/kWh entered by the user; nothing is looked up. VAT is not part of
the profile: it comes from the dated VAT rates (pricing.rates), at the rate in force
at each period's start. Values marked as VAT-inclusive are normalised to
VAT-exclusive with that rate, and VAT is added once to the VAT-exclusive total
(also to a negative total unless the site setting turns that off). The transfer fee
can follow local-time rules (Europe/Helsinki) on a 15-minute grid; rules may not
overlap, and time not covered by a rule uses the default transfer fee. The profile
never changes spot prices or forecasts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Annotated
from zoneinfo import ZoneInfo

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from spotforecast.pricing.rates import DatedRates, vat_amount

HELSINKI = ZoneInfo("Europe/Helsinki")
SLOT = timedelta(minutes=15)
SLOTS_PER_DAY = 96
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
COMPONENTS = ("margin", "transfer", "electricity_tax")
# Dates over which rule overlaps are checked: seven years cover every month and
# weekday combination, including the day after each month and year boundary.
_CHECK_FROM, _CHECK_DAYS = date(2024, 1, 1), 7 * 365 + 2

Fee = Annotated[float, Field(ge=-100, le=100, allow_inf_nan=False)]
NonNegativeFee = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]


class TariffError(ValueError):
    """A profile that cannot be used, with a message meant for the user."""


def _slot(value: str, *, allow_24: bool) -> int:
    try:
        hours, minutes = value.split(":")
        h, m = int(hours), int(minutes)
    except ValueError:
        raise ValueError(f"time {value!r} must be HH:MM") from None
    if not (0 <= h <= 23 and m in (0, 15, 30, 45)) and not (allow_24 and h == 24 and m == 0):
        raise ValueError(f"time {value!r} must be HH:MM on a 15-minute boundary (00:00 to 24:00)")
    return h * 4 + m // 15


class TransferRule(BaseModel):
    """Transfer fee for a local-time window; end <= start means the window crosses midnight.

    `days` and `months` refer to the day the window starts on, so a night rule
    22:00-07:00 on fri covers Friday 22:00 to Saturday 07:00.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    price: NonNegativeFee
    start: str
    end: str
    days: list[str] = Field(default_factory=lambda: list(DAYS))
    months: list[int] = Field(default_factory=lambda: list(range(1, 13)))

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[str]) -> list[str]:
        v = [d.lower() for d in v]
        if not v or any(d not in DAYS for d in v):
            raise ValueError(f"days must be a non-empty list of {', '.join(DAYS)}")
        return sorted(set(v), key=DAYS.index)

    @field_validator("months")
    @classmethod
    def _months(cls, v: list[int]) -> list[int]:
        if not v or any(m < 1 or m > 12 for m in v):
            raise ValueError("months must be a non-empty list of 1 to 12")
        return sorted(set(v))

    @model_validator(mode="after")
    def _times(self) -> TransferRule:
        s, e = _slot(self.start, allow_24=False), _slot(self.end, allow_24=True)
        if s == e % SLOTS_PER_DAY and e != SLOTS_PER_DAY and s != 0:
            raise ValueError(f"rule {self.name!r}: start and end are the same")
        return self

    def slots(self) -> tuple[int, int]:
        """(start, end) slot of the day; end may exceed 96 when the window crosses midnight."""
        s, e = _slot(self.start, allow_24=False), _slot(self.end, allow_24=True)
        return (s, e) if e > s else (s, e + SLOTS_PER_DAY)


class TariffInput(BaseModel):
    """What the user enters. None means "not entered", which is not the same as zero."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="default", min_length=1, max_length=60)
    margin_snt_kwh: Fee | None = None
    electricity_tax_snt_kwh: NonNegativeFee | None = None
    transfer_default_snt_kwh: NonNegativeFee | None = None
    transfer_rules: list[TransferRule] = Field(default_factory=list, max_length=24)
    # Deprecated and ignored: VAT now comes from the dated VAT rates. Still accepted
    # (and kept in old rows) so older clients do not break.
    vat_rate: Annotated[float, Field(ge=0, lt=100, allow_inf_nan=False)] | None = None
    includes_vat: dict[str, bool] = Field(default_factory=dict)
    valid_from: datetime | None = None

    @field_validator("includes_vat")
    @classmethod
    def _flags(cls, v: dict[str, bool]) -> dict[str, bool]:
        unknown = set(v) - set(COMPONENTS)
        if unknown:
            raise ValueError(f"includes_vat keys must be among {', '.join(COMPONENTS)}")
        return v

    @field_validator("valid_from")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("valid_from needs a timezone")
        return v

    @model_validator(mode="after")
    def _no_overlap(self) -> TariffInput:
        _rule_grid(self.transfer_rules)  # raises on overlap
        if self.transfer_rules and self.transfer_default_snt_kwh is None:
            raise ValueError("transfer_default_snt_kwh is needed with transfer_rules (time no rule covers)")
        return self


def _rule_grid(rules: list[TransferRule]) -> np.ndarray:
    """Rule index (or -1) for every 15-minute local slot of the check period."""
    n_days = _CHECK_DAYS
    grid = np.full((n_days + 1) * SLOTS_PER_DAY, -1, dtype=np.int16)
    days = [_CHECK_FROM + timedelta(days=i) for i in range(n_days)]
    for idx, rule in enumerate(rules):
        s, e = rule.slots()
        for i, d in enumerate(days):
            if DAYS[d.weekday()] not in rule.days or d.month not in rule.months:
                continue
            lo, hi = i * SLOTS_PER_DAY + s, i * SLOTS_PER_DAY + e
            taken = grid[lo:hi]
            if (taken >= 0).any():
                other = rules[int(taken[taken >= 0][0])].name
                raise ValueError(f"transfer rules {other!r} and {rule.name!r} overlap (e.g. on a {d:%A})")
            grid[lo:hi] = idx
    return grid


@dataclass(frozen=True)
class Profile:
    """One stored version of a profile, with VAT-exclusive values."""

    id: int | None
    version: int
    data: TariffInput
    valid_from: datetime
    valid_to: datetime | None = None

    @property
    def missing(self) -> list[str]:
        d = self.data
        fields = {
            "margin_snt_kwh": d.margin_snt_kwh,
            "electricity_tax_snt_kwh": d.electricity_tax_snt_kwh,
            "transfer_default_snt_kwh": d.transfer_default_snt_kwh,
        }
        return [k for k, v in fields.items() if v is None]

    @property
    def complete(self) -> bool:
        return not self.missing

    def _net(self, component: str, value: float, vat_rate: float) -> float:
        return value / (1 + vat_rate / 100) if self.data.includes_vat.get(component, False) else value

    @cached_property
    def _rules(self) -> list[tuple[TransferRule, int, int]]:
        return [(r, *r.slots()) for r in self.data.transfer_rules]

    def transfer_net_at(self, local: datetime, vat_rate: float) -> float:
        """VAT-exclusive transfer fee for the 15-minute slot starting at `local` (Helsinki time)."""
        slot = local.hour * 4 + local.minute // 15
        today, yesterday = local.date(), local.date() - timedelta(days=1)
        for rule, s, e in self._rules:
            for day, offset in ((today, 0), (yesterday, SLOTS_PER_DAY)):
                if DAYS[day.weekday()] in rule.days and day.month in rule.months and s <= slot + offset < e:
                    return self._net("transfer", rule.price, vat_rate)
        return self._net("transfer", self.data.transfer_default_snt_kwh or 0.0, vat_rate)

    def transfer_segments(
        self, start: datetime, end: datetime, vat: DatedRates
    ) -> list[tuple[datetime, datetime, float]]:
        """Split [start, end) at tariff boundaries: (from, to, VAT-exclusive transfer fee).

        A fee entered with VAT is made VAT-exclusive with the rate in force at each slot.
        """
        segments: list[tuple[datetime, datetime, float]] = []
        rates: list[float | None] = []
        t = start
        while t < end:
            nxt = min(t + SLOT, end)
            rate = vat.at(t)
            fee = self.transfer_net_at(t.astimezone(HELSINKI), rate or 0.0)
            # A segment never spans a VAT change, so its start's rate holds for all of it.
            if segments and math.isclose(segments[-1][2], fee) and segments[-1][1] == t and rates[-1] == rate:
                segments[-1] = (segments[-1][0], nxt, fee)
            else:
                segments.append((t, nxt, fee))
                rates.append(rate)
            t = nxt
        return segments

    def breakdown(
        self, spot_snt: float, transfer_net: float, vat_rate: float, vat_on_negative: bool = True
    ) -> dict[str, float]:
        """Components in c/kWh for one spot price and a (time-weighted) transfer fee."""
        d = self.data
        margin = self._net("margin", d.margin_snt_kwh or 0.0, vat_rate)
        tax = self._net("electricity_tax", d.electricity_tax_snt_kwh or 0.0, vat_rate)
        total_net = spot_snt + margin + transfer_net + tax
        vat = vat_amount(total_net, vat_rate, vat_on_negative)
        return {
            "spot": spot_snt,
            "margin": margin,
            "transfer": transfer_net,
            "electricity_tax": tax,
            "vat": vat,
            "total_net": total_net,
            "total_gross": total_net + vat,
            "vat_rate": vat_rate,
        }

    def gross(
        self, spot_snt: float, transfer_net: float, vat_rate: float, vat_on_negative: bool = True
    ) -> float:
        return self.breakdown(spot_snt, transfer_net, vat_rate, vat_on_negative)["total_gross"]


def mean_transfer(profile: Profile, start: datetime, end: datetime, vat: DatedRates) -> float:
    segs = profile.transfer_segments(start, end, vat)
    total = sum((b - a).total_seconds() for a, b, _ in segs)
    return sum((b - a).total_seconds() * fee for a, b, fee in segs) / total


class ProfileHistory:
    """All versions of a profile; a period uses the version valid at its start.

    Also carries what turns a VAT-exclusive total into one with VAT: the dated VAT
    rates and whether VAT applies to a negative total.
    """

    def __init__(self, versions: list[Profile], vat: DatedRates | None = None, vat_on_negative: bool = True):
        self.versions = sorted(versions, key=lambda p: p.valid_from)
        self.vat = vat if vat is not None else DatedRates([])
        self.vat_on_negative = vat_on_negative

    @property
    def current(self) -> Profile | None:
        return self.versions[-1] if self.versions else None

    def at(self, ts: datetime) -> Profile | None:
        for p in reversed(self.versions):
            if p.valid_from <= ts and (p.valid_to is None or ts < p.valid_to):
                return p
        return None


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
