"""ENTSO-E generation unit unavailability (document type A80, article 15.1.C/D).

The API answers with a ZIP of XML documents (or a single XML document), at
most 200 documents per request; the offset parameter pages through more.
Each document is one revision of one outage message.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta

from defusedxml import ElementTree

from spotforecast.collectors.entsoe import EntsoeError, _find, _findall, _local

STATUS = {"A05": "active", "A09": "cancelled", "A13": "withdrawn"}
NUCLEAR = "B14"
PAGE_SIZE = 200
MAX_OFFSET = 4800
_RESOLUTION = re.compile(r"^PT(\d+)M$")


@dataclass(frozen=True)
class AvailablePeriod:
    valid_from: datetime
    valid_to: datetime
    available_mw: float


@dataclass(frozen=True)
class OutageRevision:
    mrid: str
    revision: int
    created_at: datetime
    status: str
    business_type: str | None
    psr_type: str | None
    unit_mrid: str | None
    unit_name: str | None
    nominal_mw: float | None
    outage_start: datetime
    outage_end: datetime
    reason: str | None
    periods: tuple[AvailablePeriod, ...]


def _t(elem, path: str) -> str | None:
    node = elem
    for part in path.split("/"):
        node = _find(node, part) if node is not None else None
    return None if node is None or node.text is None else node.text.strip()


def _req(elem, path: str) -> str:
    value = _t(elem, path)
    if not value:
        raise EntsoeError(f"missing {path} in unavailability document")
    return value


def _ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _date_time(elem, prefix: str) -> datetime:
    date = _req(elem, f"{prefix}_DateAndOrTime.date")
    time = _t(elem, f"{prefix}_DateAndOrTime.time") or "00:00:00Z"
    return _ts(f"{date}T{time}")


def parse_document(body: bytes) -> list[OutageRevision]:
    root = ElementTree.fromstring(body)
    kind = _local(root.tag)
    if kind == "Acknowledgement_MarketDocument":
        reason = _find(root, "Reason")
        text = (_t(reason, "text") or "") if reason is not None else ""
        if "No matching data" in text:
            return []
        raise EntsoeError(f"ENTSO-E refused the request: {text or 'no reason given'}")
    if kind != "Unavailability_MarketDocument":
        raise EntsoeError(f"unexpected ENTSO-E document {kind}")

    mrid = _req(root, "mRID")
    revision = int(_req(root, "revisionNumber"))
    created_at = _ts(_req(root, "createdDateTime"))
    status = STATUS.get(_t(root, "docStatus/value") or "A05", "active")
    reason_node = _find(root, "Reason")
    reason = _t(reason_node, "text") if reason_node is not None else None

    out: list[OutageRevision] = []
    for series in _findall(root, "TimeSeries"):
        unit = "production_RegisteredResource.pSRType.powerSystemResources"
        nominal = _t(series, f"{unit}.nominalP") or _find_nominal(series)
        periods: list[AvailablePeriod] = []
        for period in _findall(series, "Available_Period"):
            start = _ts(_req(period, "timeInterval/start"))
            end = _ts(_req(period, "timeInterval/end"))
            match = _RESOLUTION.match(_req(period, "resolution"))
            if not match:
                raise EntsoeError(f"unsupported resolution {_t(period, 'resolution')}")
            step = timedelta(minutes=int(match.group(1)))
            points = sorted(
                (int(_req(p, "position")), float(_req(p, "quantity"))) for p in _findall(period, "Point")
            )
            # A point holds until the next point's position or the period end.
            for i, (position, quantity) in enumerate(points):
                frm = start + (position - 1) * step
                to = start + (points[i + 1][0] - 1) * step if i + 1 < len(points) else end
                if to > frm:
                    periods.append(AvailablePeriod(frm, min(to, end), quantity))
        out.append(
            OutageRevision(
                mrid=mrid,
                revision=revision,
                created_at=created_at,
                status=status,
                business_type=_t(series, "businessType"),
                psr_type=_t(series, "production_RegisteredResource.pSRType.psrType"),
                unit_mrid=_t(series, f"{unit}.mRID"),
                unit_name=_t(series, f"{unit}.name"),
                nominal_mw=float(nominal) if nominal else None,
                outage_start=_date_time(series, "start"),
                outage_end=_date_time(series, "end"),
                reason=reason,
                periods=tuple(periods),
            )
        )
    return out


def _find_nominal(series) -> str | None:
    # Some publishers nest powerSystemResources; search any *nominalP element.
    for elem in series.iter():
        if _local(elem.tag).endswith("nominalP") and elem.text:
            return elem.text.strip()
    return None


def parse_response(body: bytes) -> list[OutageRevision]:
    """Parse a ZIP of documents or a single XML document."""
    if body[:2] == b"PK":
        revisions: list[OutageRevision] = []
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            for name in sorted(archive.namelist()):
                if name.lower().endswith(".xml"):
                    revisions.extend(parse_document(archive.read(name)))
        return revisions
    return parse_document(body)


def document_count(body: bytes) -> int:
    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            return sum(1 for n in archive.namelist() if n.lower().endswith(".xml"))
    return 1 if parse_document(body) else 0
