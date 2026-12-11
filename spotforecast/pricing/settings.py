"""Installation-wide settings kept in the database and editable in the web UI."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Connection, text


class SiteSettings(BaseModel):
    """Defaults apply until the user saves something."""

    model_config = ConfigDict(extra="forbid")

    # VAT is charged on a negative total too (-2 c/kWh becomes -2.51 c/kWh at 25.5 %).
    vat_on_negative: bool = True
    # Where the installation is: days are grouped and times shown in this zone.
    # The API itself always speaks UTC intervals.
    timezone: str = "Europe/Helsinki"

    @field_validator("timezone")
    @classmethod
    def _zone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {v!r}; use an IANA name such as Europe/Helsinki") from None
        return v

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load(conn: Connection) -> SiteSettings:
    rows = conn.execute(text("SELECT key, value FROM site_settings"))
    known = set(SiteSettings.model_fields)
    return SiteSettings(**{r.key: r.value for r in rows if r.key in known})


def save(conn: Connection, data: SiteSettings, now: datetime) -> None:
    for key, value in data.model_dump().items():
        conn.execute(
            text(
                "INSERT INTO site_settings (key, value, updated_at) VALUES (:k, CAST(:v AS jsonb), :now) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at"
            ),
            {"k": key, "v": json.dumps(value), "now": now},
        )
