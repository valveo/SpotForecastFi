"""Write raw API responses to disk as gzipped JSON envelopes.

Each file holds one response page exactly as received (the body is kept as
text so its SHA-256 can be re-checked) plus when and how it was fetched.
Files are written atomically, so a crash never leaves a half written file.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import shutil
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from spotforecast.collectors.fingrid import FingridPage

ENVELOPE_SCHEMA = "spotforecast.raw/1"


def snapshot_path(root: Path, source: str, dataset_id: int | str, retrieved_at: datetime, page: int) -> Path:
    ts = retrieved_at.astimezone(UTC)
    day = ts.strftime("%Y-%m-%d")
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")
    return root / source / str(dataset_id) / day / f"{stamp}_p{page}.json.gz"


def write_page(root: Path, page: FingridPage, page_number: int, cycle_at: datetime) -> Path:
    return write_raw(
        root,
        source="fingrid",
        dataset=page.dataset_id,
        stamp_at=cycle_at,
        page_number=page_number,
        retrieved_at=page.retrieved_at,
        request={"url": page.url, "params": page.params},
        status_code=page.status_code,
        body=page.body,
        extra={"dataset_id": page.dataset_id, "cycle_at": cycle_at.astimezone(UTC).isoformat()},
    )


def write_raw(
    root: Path,
    *,
    source: str,
    dataset: int | str,
    stamp_at: datetime,
    retrieved_at: datetime,
    request: dict,
    status_code: int,
    body: bytes | None = None,
    body_bytes: bytes | None = None,
    page_number: int = 1,
    extra: dict | None = None,
) -> Path:
    """Write one raw response. Never put secrets (tokens, keys) into request.

    body is UTF-8 text; body_bytes is binary (e.g. ZIP) and is stored base64 encoded.
    """
    if (body is None) == (body_bytes is None):
        raise ValueError("give exactly one of body and body_bytes")
    raw = body if body is not None else body_bytes
    envelope = {
        "schema": ENVELOPE_SCHEMA,
        "source": source,
        "dataset": str(dataset),
        **(extra or {}),
        "retrieved_at": retrieved_at.astimezone(UTC).isoformat(),
        "request": request,
        "status_code": status_code,
        "body_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if body is not None:
        envelope["body"] = body.decode("utf-8")
    else:
        envelope["body_base64"] = base64.b64encode(raw).decode("ascii")
    path = snapshot_path(root, source, dataset, stamp_at, page_number)
    _atomic_write_gzip(path, json.dumps(envelope, ensure_ascii=False).encode("utf-8"))
    return path


def read_envelope(path: Path) -> dict:
    with gzip.open(path, "rb") as fh:
        envelope = json.loads(fh.read())
    if "body_base64" in envelope:
        raw = base64.b64decode(envelope["body_base64"])
    else:
        raw = envelope["body"].encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != envelope["body_sha256"]:
        raise ValueError(f"checksum mismatch in {path}")
    return envelope


def _atomic_write_gzip(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".gz")
    try:
        with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            gz.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_status(root: Path, status: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".tmp-status-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(status, fh, indent=2, sort_keys=True)
    os.replace(tmp, root / "status.json")


def read_status(root: Path) -> dict:
    try:
        return json.loads((root / "status.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def prune(root: Path, retention_days: int, today: date) -> int:
    """Delete day folders older than retention_days. 0 disables pruning."""
    if retention_days <= 0:
        return 0
    cutoff = today - timedelta(days=retention_days)
    removed = 0
    for day_dir in root.glob("*/*/*"):
        if not day_dir.is_dir():
            continue
        try:
            day = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(day_dir)
            removed += 1
    return removed
