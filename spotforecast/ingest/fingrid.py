"""Load Fingrid data into the database.

- Archived forecast snapshots become one source_run each, with their rows in
  input_forecasts. available_at is the real fetch time (availability_basis
  'retrieved'): Fingrid does not say when a forecast version was issued.
- Realised values go to observations; a later revision replaces the value.
Both are idempotent: importing the same file or rows again changes nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import insert

from spotforecast.archive import raw_store
from spotforecast.collectors.fingrid import FingridPage
from spotforecast.collectors.fingrid_datasets import DATASETS, FingridDataset
from spotforecast.db.models import InputForecast, Observation, SourceRun
from spotforecast.db.session import batches

log = logging.getLogger(__name__)

AREA = "FI"


@dataclass(frozen=True)
class Row:
    valid_from: datetime
    valid_to: datetime
    value: float | None


def parse_time(raw: str) -> datetime:
    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {raw!r}")
    return ts


def parse_rows(payload: Any, dataset: FingridDataset) -> tuple[list[Row], int]:
    """Rows of one response page, plus how many invalid rows were skipped."""
    rows: list[Row] = []
    skipped = 0
    for item in payload.get("data") or []:
        try:
            start = parse_time(item["startTime"])
            end = parse_time(item["endTime"])
            value = item.get("value")
            value = None if value is None else float(value)
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        if end <= start:
            if dataset.instant_length is None:
                skipped += 1
                continue
            end = start + dataset.instant_length
        rows.append(Row(start, end, value))
    return rows, skipped


def import_snapshot(conn: Connection, path: Path, archive_root: Path) -> int | None:
    """Import one archived page. Returns the new run id, or None if already imported."""
    envelope = raw_store.read_envelope(path)
    dataset = DATASETS.get(int(envelope["dataset_id"]))
    if dataset is None or dataset.kind != "forecast":
        return None
    retrieved_at = datetime.fromisoformat(envelope["retrieved_at"])
    run_id = conn.execute(
        insert(SourceRun)
        .values(
            source="fingrid",
            dataset=str(dataset.id),
            retrieved_at=retrieved_at,
            available_at=retrieved_at,
            availability_basis="retrieved",
            status="ok",
            payload_sha256=envelope["body_sha256"],
            raw_path=path.relative_to(archive_root).as_posix(),
        )
        .on_conflict_do_nothing(constraint="uq_source_runs_fetch")
        .returning(SourceRun.id)
    ).scalar()
    if run_id is None:
        return None
    rows, skipped = parse_rows(json.loads(envelope["body"]), dataset)
    if skipped:
        log.warning("%s: skipped %d invalid row(s)", path.name, skipped)
    if rows:
        conn.execute(
            insert(InputForecast).on_conflict_do_nothing(constraint="uq_input_forecasts_key"),
            [
                {
                    "run_id": run_id,
                    "source": "fingrid",
                    "metric": dataset.metric,
                    "area": AREA,
                    "retrieved_at": retrieved_at,
                    "available_at": retrieved_at,
                    "valid_from": r.valid_from,
                    "valid_to": r.valid_to,
                    "value": r.value,
                    "unit": dataset.unit,
                }
                for r in rows
            ],
        )
    return run_id


def archive_files(root: Path) -> Iterator[Path]:
    yield from sorted((root / "fingrid").glob("*/*/*.json.gz"))


def import_archive(engine, root: Path, files: Iterable[Path] | None = None) -> int:
    """Import every archived snapshot not yet in the database. One transaction per file."""
    imported = 0
    with engine.connect() as conn:
        known = {
            p
            for (p,) in conn.execute(
                select(SourceRun.raw_path).where(
                    SourceRun.source == "fingrid", SourceRun.raw_path.is_not(None)
                )
            )
        }
    for path in files if files is not None else archive_files(root):
        if path.relative_to(root).as_posix() in known:
            continue
        try:
            with engine.begin() as conn:
                if import_snapshot(conn, path, root) is not None:
                    imported += 1
        except (ValueError, OSError, KeyError) as exc:
            log.error("cannot import %s: %s", path, exc)
    return imported


def store_observations(conn: Connection, dataset: FingridDataset, pages: list[FingridPage]) -> int:
    """Upsert realised values. Returns how many rows were written."""
    if not pages:
        return 0
    received_at = max(p.retrieved_at for p in pages)
    digest = hashlib.sha256(b"".join(p.body for p in pages)).hexdigest()
    run_id = conn.execute(
        insert(SourceRun)
        .values(
            source="fingrid",
            dataset=str(dataset.id),
            retrieved_at=received_at,
            available_at=received_at,
            availability_basis="retrieved",
            status="ok",
            payload_sha256=digest,
        )
        .on_conflict_do_nothing(constraint="uq_source_runs_fetch")
        .returning(SourceRun.id)
    ).scalar()
    rows: list[Row] = []
    for page in pages:
        parsed, skipped = parse_rows(page.json(), dataset)
        rows.extend(parsed)
        if skipped:
            log.warning("dataset %s: skipped %d invalid row(s)", dataset.id, skipped)
    # The same period can appear on two pages; keep the last value.
    rows = list({(r.valid_from, r.valid_to): r for r in rows}.values())
    if not rows:
        return 0
    values = [
        {
            "source": "fingrid",
            "metric": dataset.metric,
            "area": AREA,
            "valid_from": r.valid_from,
            "valid_to": r.valid_to,
            "value": r.value,
            "unit": dataset.unit,
            "received_at": received_at,
            "run_id": run_id,
        }
        for r in rows
    ]
    # Batches stay in the caller's transaction, so a failure still rolls back everything.
    for batch in batches(values):
        stmt = insert(Observation).values(batch)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_observations_key",
            set_={
                "value": stmt.excluded.value,
                "received_at": stmt.excluded.received_at,
                "run_id": stmt.excluded.run_id,
            },
            where=Observation.value.is_distinct_from(stmt.excluded.value),
        )
        conn.execute(stmt)
    return len(rows)
