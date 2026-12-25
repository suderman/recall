"""Capture Immich asset metadata, and photo captions, for a bounded window of local days.

Each kept asset becomes one raw record built from an explicit allowlist: no coordinates,
images, thumbhash, server paths, owner profile, birth dates or face boxes. Only the key
owner's own timeline photos and videos are kept. A photo's preview is held in memory while
a local model describes it; its coordinates only while the city is looked up.
"""

from __future__ import annotations

import io
import math
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from recall.connectors.immich.client import PAGE_SIZE, ImmichClient, ImmichError, blank
from recall.normalize.time import day_bounds, event_date, event_datetime, local_date_for_timestamp
from recall.photos.caption import PER_DAY, Captioner, sample
from recall.photos.places import place_name
from recall.storage.jsonl import iter_jsonl, write_jsonl
from recall.storage.paths import RecallPaths

SOURCE = "immich"
MAX_DAYS = 31
# Exclude temporary scans from older imports.
SCAN_PREFIXES = ("june-scan.", "recall-scan-")
EXIF_FIELDS = (
    "dateTimeOriginal",
    "timeZone",
    "city",
    "state",
    "country",
    "make",
    "model",
    "description",
    "rating",
)


@dataclass(slots=True)
class ImmichCaptureResult:
    version: str
    paging: str
    owner_id: str
    captured: int = 0
    unchanged: int = 0
    captioned: int = 0
    caption_error: str | None = None
    fetched: int = 0
    pages: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    truncated: str | None = None
    path: Path | None = None


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str | None:
    text = blank(value)
    if text is None:
        return None
    try:
        return _utc(event_datetime(text))
    except ValueError:
        return None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _place(exif: dict[str, Any]) -> str | None:
    """City-level place from the coordinates, else the one Immich recorded."""
    lat, lon = exif.get("latitude"), exif.get("longitude")
    if isinstance(lat, int | float) and isinstance(lon, int | float):
        if place := place_name(lat, lon):
            return place
    return ", ".join(v for k in ("city", "state", "country") if (v := blank(exif.get(k)))) or None


def latest_records(paths: RecallPaths, host: str, owner: str) -> dict[str, dict[str, Any]]:
    """Asset IDs are local to an Immich library."""
    latest = {}
    for path in paths.raw_capture_files(SOURCE, "assets.jsonl"):
        for _, row in iter_jsonl(path):
            if row["server"]["host"] == host and row["asset"]["ownerId"] == owner:
                latest[row["asset"]["id"]] = row
    return latest


def asset_record(
    asset: dict[str, Any],
    *,
    account: str,
    server: dict[str, str],
    received_at: str,
) -> dict[str, Any]:
    """The allowlisted raw record for one asset. Add a field here only by policy."""
    exif = asset.get("exifInfo") if isinstance(asset.get("exifInfo"), dict) else {}
    stack = asset.get("stack") if isinstance(asset.get("stack"), dict) else {}
    return {
        "source": SOURCE,
        "account": account,
        "capture_mode": "metadata-search",
        "received_at": received_at,
        "server": dict(server),
        "asset": {
            "id": str(asset["id"]),
            "ownerId": str(asset["ownerId"]),
            "type": blank(asset.get("type")),
            "originalMimeType": blank(asset.get("originalMimeType")),
            "originalFileName": blank(asset.get("originalFileName")),
            "checksum": blank(asset.get("checksum")),
            "fileCreatedAt": _iso(asset.get("fileCreatedAt")),
            "localDateTime": blank(asset.get("localDateTime")),
            "createdAt": _iso(asset.get("createdAt")),
            "updatedAt": _iso(asset.get("updatedAt")),
            "visibility": blank(asset.get("visibility")),
            "isTrashed": bool(asset.get("isTrashed")),
            "isFavorite": bool(asset.get("isFavorite")),
            "duration": _int(asset.get("duration")),
            "width": _int(asset.get("width")),
            "height": _int(asset.get("height")),
            "livePhotoVideoId": blank(asset.get("livePhotoVideoId")),
            "stack_size": _int(stack.get("assetCount")),
            "tags": sorted(
                {
                    value
                    for tag in asset.get("tags") or []
                    if isinstance(tag, dict) and (value := blank(tag.get("value")))
                }
            ),
        },
        "exif": {
            name: (_int(exif.get(name)) if name == "rating" else blank(exif.get(name)))
            for name in EXIF_FIELDS
        },
        "place": _place(exif),
        "caption": None,
        "people": [
            {
                "id": str(person["id"]),
                # A person Jon hid in Immich is counted, never named.
                "name": None if person.get("isHidden") else blank(person.get("name")),
                "isHidden": bool(person.get("isHidden")),
            }
            for person in asset.get("people") or []
            if isinstance(person, dict) and blank(person.get("id"))
        ],
    }


def _skip_reason(
    asset: dict[str, Any], owner_id: str, start: datetime, end: datetime
) -> str | None:
    if not blank(asset.get("id")):
        return "no_id"
    if blank(asset.get("ownerId")) != owner_id:
        return "other_owner"
    if blank(asset.get("visibility")) != "timeline":
        return "not_timeline"
    if asset.get("isTrashed"):
        return "trashed"
    if blank(asset.get("type")) not in {"IMAGE", "VIDEO"}:
        return "type"
    if (blank(asset.get("originalFileName")) or "").startswith(SCAN_PREFIXES):
        return "scan_upload"
    taken = _iso(asset.get("fileCreatedAt"))
    if taken is None or not start <= event_datetime(taken) < end:
        return "outside_window"
    return None


def _add_captions(
    client: ImmichClient,
    captioner: Captioner,
    records: list[dict[str, Any]],
    timezone_name: str,
    expired: Callable[[], bool],
) -> int:
    """Describe up to PER_DAY photos of each local day, newest day first."""
    days: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record["asset"]["type"] == "IMAGE":
            day = event_date(record["asset"]["fileCreatedAt"], timezone_name)
            days.setdefault(day, []).append(record)
    made = 0
    for day in sorted(days, reverse=True):
        room = PER_DAY - sum(1 for record in days[day] if record["caption"])
        for record in sample(
            [record for record in days[day] if not record["caption"]],
            key=lambda r: (r["asset"]["fileCreatedAt"], r["asset"]["id"]),
            first=lambda r: r["asset"]["isFavorite"] or any(p["name"] for p in r["people"]),
            limit=room,
        ):
            if expired() or not captioner.available:
                return made
            try:
                with Image.open(io.BytesIO(client.preview(record["asset"]["id"]))) as image:
                    if expired():
                        return made
                    record["caption"] = captioner.caption(image)
            except (ImmichError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                continue  # no preview yet, or not an image; tried again next night
            made += record["caption"] is not None
    return made


def capture_immich(
    paths: RecallPaths,
    client: ImmichClient,
    *,
    first: str,
    last: str,
    timezone_name: str,
    account: str = "personal",
    max_assets: int = 2000,
    max_seconds: float = 600.0,
    captioner: Captioner | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> ImmichCaptureResult:
    """Append one raw record per new or changed asset taken on local days first..last.

    Writes once, after the search ends or a limit stops it; a failure writes nothing.
    A missing caption never fails the capture. The capture day's file is created even
    when nothing changed, which is what tells a quiet day from a missed one.
    """
    start_day, end_day = Date.fromisoformat(first), Date.fromisoformat(last)
    if end_day < start_day:
        raise ValueError("--to must be on or after --from")
    if (end_day - start_day).days + 1 > MAX_DAYS:
        raise ValueError(f"Capture at most {MAX_DAYS} days at a time")
    if max_assets < 1 or not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("Limits must be positive")
    deadline = clock() + max_seconds
    start, _ = day_bounds(first, timezone_name)
    _, end = day_bounds(last, timezone_name)

    version = client.version()
    paging = version.paging
    client.check_permissions()
    owner_id = client.owner_id()
    result = ImmichCaptureResult(version=str(version), paging=paging, owner_id=owner_id)

    def expired() -> bool:
        if clock() < deadline:
            return False
        result.truncated = "max_seconds"
        return True

    received_at = _utc(now())
    host = client.origin.split("://", 1)[1]
    server = {"url": client.origin, "host": host, "version": str(version), "owner_id": owner_id}

    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    pages = client.search_taken(
        version,
        taken_from=_utc(start),
        taken_before=_utc(end),
        page_size=min(PAGE_SIZE, max_assets),
    )
    for page, has_more in pages:
        result.pages += 1
        for asset in page:
            if result.fetched >= max_assets:
                result.truncated = "max_assets"
                break
            if expired():
                break
            result.fetched += 1
            if not isinstance(asset, dict):
                result.skipped["malformed"] += 1
                continue
            reason = _skip_reason(asset, owner_id, start, end)
            if reason is None and str(asset["id"]) in seen:
                reason = "repeat"
            if reason is not None:
                result.skipped[reason] += 1
                continue
            seen.add(str(asset["id"]))
            records.append(
                asset_record(asset, account=account, server=server, received_at=received_at)
            )
        if has_more and result.fetched >= max_assets:
            result.truncated = "max_assets"
        if result.truncated or expired():
            break
    pages.close()

    saved = latest_records(paths, host, owner_id)
    for record in records:
        before = saved.get(record["asset"]["id"])
        if before and before["asset"]["checksum"] == record["asset"]["checksum"]:
            record["caption"] = before["caption"]
    if captioner is not None:
        result.captioned = _add_captions(client, captioner, records, timezone_name, expired)
        result.caption_error = captioner.error

    def content(record: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in record.items() if k not in {"received_at", "server"}}

    changed = [
        record
        for record in records
        if (before := saved.get(record["asset"]["id"])) is None
        or content(before) != content(record)
    ]
    path = paths.raw_capture_dir(SOURCE, local_date_for_timestamp(received_at)) / "assets.jsonl"
    write_jsonl(path, changed, append=True, durable=True)
    result.path = path
    result.captured, result.unchanged = len(changed), len(records) - len(changed)
    return result


__all__ = ["ImmichCaptureResult", "ImmichError", "asset_record", "capture_immich"]
