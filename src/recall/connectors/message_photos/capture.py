"""Describe the photos in recent BlueBubbles messages. No image is ever written to disk.

Reads the normalized BlueBubbles replay for its attachments, fetches each original into
memory, and keeps its capture time, city, checksum and a local model's caption. A photo
that is also in the author's Immich library gains the people named there.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from PIL import Image

from recall.connectors.immich.client import ImmichClient, ImmichError, blank
from recall.normalize.time import local_date_for_timestamp
from recall.photos.caption import Captioner
from recall.photos.places import place_name
from recall.storage.jsonl import iter_jsonl, read_jsonl, write_jsonl
from recall.storage.paths import RecallPaths

SOURCE = "message-photo"
FILENAME = "photos.jsonl"
TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
MAX_BYTES = 25 * 1024 * 1024


@dataclass(slots=True)
class MessagePhotoResult:
    counts: Counter[str] = field(default_factory=Counter)
    caption_error: str | None = None
    library_error: str | None = None
    truncated: str | None = None
    path: Path | None = None


def fetch_attachment(client: httpx.Client, server_url: str, password: str, guid: str) -> bytes:
    """One original attachment. Errors never carry the URL, which holds the password."""
    data = bytearray()
    url = f"{server_url.rstrip('/')}/api/v1/attachment/{quote(guid, safe='')}/download"
    try:
        with client.stream("GET", url, params={"guid": password, "original": "true"}) as response:
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ValueError("too large")
                data += chunk
    except httpx.HTTPError as exc:
        raise ValueError(type(exc).__name__) from None
    return bytes(data)


def _degrees(values: Any, reference: Any) -> float | None:
    try:
        degrees, minutes, seconds = (float(value) for value in values)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    total = degrees + minutes / 60 + seconds / 3600
    return -total if str(reference).strip("\0 ").upper() in {"S", "W"} else total


def exif_facts(image: Image.Image) -> dict[str, str | None]:
    """Local capture time, UTC offset, camera and city. Coordinates go no further than here."""
    exif = image.getexif()
    detail, gps = exif.get_ifd(0x8769), exif.get_ifd(0x8825)
    taken = re.fullmatch(r"(\d{4}):(\d\d):(\d\d) (\d\d:\d\d:\d\d)", str(detail.get(36867) or ""))
    offset = re.fullmatch(r"[+-]\d\d:\d\d", str(detail.get(36881) or ""))
    lat, lon = _degrees(gps.get(2), gps.get(1)), _degrees(gps.get(4), gps.get(3))
    return {
        "local_time": f"{taken[1]}-{taken[2]}-{taken[3]}T{taken[4]}" if taken else None,
        "offset": offset[0] if offset else None,
        "camera": blank(str(exif.get(272) or "").strip("\0 ")),
        "place": place_name(lat, lon) if lat is not None and lon is not None else None,
    }


def _library(client: ImmichClient, version: Any, owner: str, data: bytes) -> dict | None:
    checksum = base64.b64encode(hashlib.sha1(data).digest()).decode()
    asset = client.find_original(version, checksum, owner)
    if asset is None:
        return None
    people = [p for p in asset.get("people") or [] if isinstance(p, dict) and not p.get("isHidden")]
    return {
        "asset_id": str(asset["id"]),
        "people": sorted({name for p in people if (name := blank(p.get("name")))}),
    }


def capture_message_photos(
    paths: RecallPaths,
    messages: RecallPaths,
    client: httpx.Client,
    *,
    server_url: str,
    password: str,
    days: list[str],
    captioner: Captioner | None = None,
    immich: ImmichClient | None = None,
    max_images: int = 200,
    max_seconds: float = 600.0,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> MessagePhotoResult:
    """Append a record per newly described photo on DAYS, newest day first.

    A failed fetch is not recorded, so it is tried again while its day is in range. A
    photo without a caption is fetched again only when a captioner can now describe it.
    """
    if max_images < 1 or not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("Limits must be positive")
    result = MessagePhotoResult()
    deadline = time.monotonic() + max_seconds
    received_at = now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    saved = {
        row["parent"]["artifact_id"]: row
        for path in paths.raw_capture_files(SOURCE, FILENAME)
        for _, row in iter_jsonl(path)
    }
    version = owner = None
    if immich is not None:
        try:
            version = immich.version()
            immich.check_permissions()
            owner = immich.owner_id()
        except ImmichError as exc:
            result.library_error = str(exc)
    records = []
    fetched = 0
    for day in sorted(days, reverse=True):
        event_path = messages.normalized_event_path(day)
        artifact_path = messages.artifact_metadata_path("bluebubbles", day)
        if not event_path.exists() or not artifact_path.exists():
            continue
        events = {
            row["event_id"]: row for row in read_jsonl(event_path) if row["source"] == "bluebubbles"
        }
        for artifact in read_jsonl(artifact_path):
            event = next((events[i] for i in artifact["event_ids"] if i in events), None)
            if artifact["mime_type"] not in TYPES or event is None:
                continue
            before = saved.get(artifact["artifact_id"])
            if before and (before["status"] != "ok" or before["caption"]):
                result.counts["done"] += 1
                continue
            if before and (captioner is None or not captioner.available):
                result.counts["waiting"] += 1
                continue
            if fetched >= max_images or time.monotonic() >= deadline:
                result.truncated = "max_images" if fetched >= max_images else "max_seconds"
                break
            record: dict[str, Any] = {
                "source": SOURCE,
                "account": event.get("account") or "personal",
                "received_at": received_at,
                "parent": {
                    "source": "bluebubbles",
                    "event_id": event["event_id"],
                    "artifact_id": artifact["artifact_id"],
                    "timestamp": event["timestamp"],
                    "conversation_id": event.get("conversation_id"),
                    "conversation_label": event.get("conversation_label"),
                    "sender_identity_id": event.get("sender_identity_id"),
                    "from_me": "from_me" in (event.get("tags") or []),
                },
                "status": "ok",
                "error": None,
                "image": None,
                "library": None,
                "caption": None,
            }
            fetched += 1
            try:
                data = fetch_attachment(client, server_url, password, artifact["source_object_id"])
            except ValueError as exc:
                result.counts["too_large" if str(exc) == "too large" else "fetch_failed"] += 1
                if not before and str(exc) == "too large":
                    records.append({**record, "status": "skipped", "error": "too large"})
                continue
            try:
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    record["image"] = {
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "bytes": len(data),
                        "width": image.width,
                        "height": image.height,
                        **exif_facts(image),
                    }
                    if captioner is not None:
                        record["caption"] = captioner.caption(image)
            except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                result.counts["unreadable"] += 1
                # A bad retry must not supersede an earlier, readable observation.
                if not before:
                    records.append({**record, "status": "skipped", "error": "unreadable image"})
                continue
            if immich is not None and owner is not None and result.library_error is None:
                try:
                    record["library"] = _library(immich, version, owner, data)
                except ImmichError as exc:
                    result.library_error = str(exc)
            if before and not record["caption"]:
                result.counts["waiting"] += 1
                continue
            result.counts["captioned" if record["caption"] else "no_caption"] += 1
            records.append(record)
        if result.truncated:
            break
    if captioner is not None:
        result.caption_error = captioner.error
    # Created even when empty, so a day without photos is not a missed day.
    path = paths.raw_capture_dir(SOURCE, local_date_for_timestamp(received_at)) / FILENAME
    write_jsonl(path, records, append=True, durable=True)
    result.path = path
    return result
