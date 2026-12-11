"""Versioned storage of price profiles: an update adds a version and closes the previous one."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Connection, text

from spotforecast.pricing.tariff import EPOCH, Profile, ProfileHistory, TariffError, TariffInput

KEY = "default"


def _profile(row) -> Profile:
    data = TariffInput(
        name=row.name,
        margin_snt_kwh=row.margin_snt_kwh,
        electricity_tax_snt_kwh=row.electricity_tax_snt_kwh,
        transfer_default_snt_kwh=row.transfer_default_snt_kwh,
        transfer_rules=row.transfer_rules or [],
        vat_rate=row.vat_rate,
        includes_vat=row.input_vat_flags or {},
    )
    return Profile(row.id, row.version, data, row.valid_from, row.valid_to)


def load_history(conn: Connection, key: str = KEY) -> ProfileHistory:
    """The profile versions with the dated VAT rates and the VAT-on-negative setting."""
    from spotforecast.pricing import rates, settings

    rows = conn.execute(
        text(
            "SELECT id, version, name, margin_snt_kwh, electricity_tax_snt_kwh, transfer_default_snt_kwh, "
            "transfer_rules, vat_rate, input_vat_flags, valid_from, valid_to "
            "FROM tariff_profiles WHERE profile_key = :key ORDER BY version"
        ),
        {"key": key},
    )
    versions = [_profile(r) for r in rows]
    return ProfileHistory(versions, rates.load(conn), settings.load(conn).vat_on_negative)


def save(conn: Connection, data: TariffInput, now: datetime, key: str = KEY) -> Profile:
    """Store a new version. The first version applies to all history unless valid_from is given."""
    current = conn.execute(
        text(
            "SELECT version, valid_from FROM tariff_profiles WHERE profile_key = :key "
            "ORDER BY version DESC LIMIT 1 FOR UPDATE"
        ),
        {"key": key},
    ).first()
    valid_from = data.valid_from or (EPOCH if current is None else now)
    if current is not None and valid_from <= current.valid_from:
        raise TariffError("valid_from must be after the current version's valid_from")
    version = 1 if current is None else current.version + 1
    if current is not None:
        conn.execute(
            text("UPDATE tariff_profiles SET valid_to = :t WHERE profile_key = :key AND version = :v"),
            {"t": valid_from, "key": key, "v": current.version},
        )
    payload = data.model_dump(mode="json")
    row = conn.execute(
        text(
            "INSERT INTO tariff_profiles (profile_key, version, name, margin_snt_kwh, "
            "electricity_tax_snt_kwh, transfer_default_snt_kwh, transfer_rules, vat_rate, input_vat_flags, "
            "valid_from, updated_at) "
            "VALUES (:key, :version, :name, :margin, :tax, :transfer, CAST(:rules AS jsonb), :vat, "
            "CAST(:flags AS jsonb), :valid_from, :now) RETURNING id"
        ),
        {
            "key": key,
            "version": version,
            "name": data.name,
            "margin": data.margin_snt_kwh,
            "tax": data.electricity_tax_snt_kwh,
            "transfer": data.transfer_default_snt_kwh,
            "rules": _json(payload["transfer_rules"]),
            "vat": data.vat_rate,
            "flags": _json(payload["includes_vat"]),
            "valid_from": valid_from,
            "now": now,
        },
    ).scalar_one()
    return Profile(row, version, data.model_copy(update={"valid_from": None}), valid_from)


def _json(value) -> str:
    return json.dumps(value)
