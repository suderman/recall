"""Normalize captured Immich asset metadata and record Immich people as identities.

One event per asset: its latest observation across every capture day wins, so an asset
whose date was edited in Immich leaves its old day. Immich people become unlinked
``immich_person`` identities; nothing here links them to Recall people.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from recall.entities.enrich import enrich_events_with_people
from recall.entities.storage import upsert_identities, upsert_identity_aliases
from recall.normalize.events import NormalizedEvent, RawReference
from recall.normalize.time import event_date
from recall.storage.jsonl import (
    iter_jsonl,
    read_jsonl,
    write_artifact_metadata,
    write_normalized_events,
)
from recall.storage.paths import RecallPaths

SOURCE = "immich"
FILENAME = "assets.jsonl"


def _digest(parts: list[str], size: int) -> str:
    text = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:size]


def _key(row: dict[str, Any]) -> tuple[str, str, str]:
    server, asset = row["server"], row["asset"]
    return str(server["host"]), str(asset["ownerId"]), str(asset["id"])


def event_id(row: dict[str, Any]) -> str:
    return f"evt_{_digest(['immich-asset-v1', *_key(row)], 20)}"


def person_identity(row: dict[str, Any], person_id: str) -> str:
    host, owner, _ = _key(row)
    return f"ident_immich_person_{_digest([host, owner, person_id], 16)}"


def owner_identity(row: dict[str, Any]) -> str:
    host, owner, _ = _key(row)
    return f"ident_immich_user_{_digest([host, owner], 16)}"


@lru_cache(maxsize=1)
def _observations(
    signature: tuple[tuple[str, int, int], ...],
) -> tuple[dict[tuple[str, str, str], tuple[str, int]], set[tuple[str, str]]]:
    """Latest raw locations and all observed taken times, including superseded dates."""
    latest = {}
    taken = set()
    for name, _, _ in signature:
        path = Path(name)
        for number, row in iter_jsonl(path):
            latest[_key(row)] = (path.parent.name, number)
            if timestamp := row["asset"].get("fileCreatedAt"):
                taken.add((row.get("account") or "personal", timestamp))
    return latest, taken


def observed_immich_days(paths: RecallPaths, timezone_name: str, account: str | None) -> set[str]:
    """A later edit can empty a day even if every photo was uploaded days later."""
    _, taken = _observations(paths.raw_capture_signature(SOURCE, FILENAME))
    return {
        event_date(timestamp, timezone_name)
        for owner, timestamp in taken
        if account is None or owner == account
    }


def _named(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in row.get("people") or [] if p.get("name") and not p.get("isHidden")]


def _clock(local: str | None) -> str | None:
    # localDateTime is wall-clock time written as UTC ("2026-12-11T11:02:11.000Z").
    return local[11:16] if local and len(local) >= 16 else None


def _camera(exif: dict[str, Any]) -> str | None:
    make, model = exif.get("make"), exif.get("model")
    if make and model and str(model).lower().startswith(str(make).lower()):
        return str(model)
    return " ".join(str(part) for part in (make, model) if part) or None


def _duration(milliseconds: int | None) -> str | None:
    if not milliseconds:
        return None
    seconds = round(milliseconds / 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _text(row: dict[str, Any], place: str | None, camera: str | None) -> str:
    asset, exif = row["asset"], row.get("exif") or {}
    photo = "Photo" if camera else "Image"
    kind = "Video" if asset.get("type") == "VIDEO" else photo
    head = kind
    if kind == "Video" and (length := _duration(asset.get("duration"))):
        head += f" ({length})"
    if clock := _clock(asset.get("localDateTime")):
        head += f" {'taken' if camera or kind == 'Video' else 'dated'} {clock} local time"
    if place:
        head += f" in {place}"
    if camera:
        head += f" ({camera})"
    if asset.get("isFavorite"):
        head += ", favorite"
    parts = [head + "."]
    named = [p["name"] for p in _named(row)]
    unnamed = len(row.get("people") or []) - len(named)
    if named or unnamed:
        people = ", ".join(named) if named else ""
        if unnamed:
            extra = f"{unnamed} unnamed {'person' if unnamed == 1 else 'people'}"
            people = f"{people}, plus {extra}" if people else extra
        parts.append(f"People: {people}.")
    if asset.get("tags"):
        parts.append(f"Tags: {', '.join(asset['tags'])}.")
    if exif.get("description"):
        parts.append(f"Description: {exif['description']}")
    if caption := (row.get("caption") or {}).get("text"):
        parts.append(f"Shows (described by a local model): {caption}")
    return " ".join(parts)


def _event(row: dict[str, Any], raw_path: str, date: str, line: int) -> NormalizedEvent:
    asset, exif, server = row["asset"], row.get("exif") or {}, row["server"]
    place = row.get("place")
    camera = _camera(exif)
    named = _named(row)
    fragment = {
        "asset_id": asset["id"],
        "type": asset.get("type"),
        "file_name": asset.get("originalFileName"),
        "local_time": asset.get("localDateTime"),
        "time_zone": exif.get("timeZone"),
        "place": place,
        "camera": camera,
        "favorite": bool(asset.get("isFavorite")),
        "captioned": bool(row.get("caption")),
        "tags": list(asset.get("tags") or []),
        "people": [p["name"] for p in named],
        "unnamed_people": len(row.get("people") or []) - len(named),
        "stack_size": asset.get("stack_size"),
        "duration_ms": asset.get("duration"),
    }
    return NormalizedEvent(
        event_id=event_id(row),
        source=SOURCE,
        account=str(row.get("account") or "personal"),
        timestamp=asset["fileCreatedAt"],
        date=date,
        kind="video" if asset.get("type") == "VIDEO" else "photo",
        sender_identity_id=owner_identity(row),
        participant_identity_ids=sorted({person_identity(row, p["id"]) for p in named}),
        text=_text(row, place, camera),
        source_urls=[f"{server['url']}/photos/{asset['id']}"],
        raw_ref=RawReference(
            source=SOURCE, path=raw_path, locator={"line": line, "asset_id": asset["id"]}
        ),
        raw_fragment={key: value for key, value in fragment.items() if value not in (None, [])},
        tags=["video" if asset.get("type") == "VIDEO" else "photo", SOURCE],
    )


def normalize_immich_day(paths: RecallPaths, *, date: str) -> tuple[Path, Path]:
    paths.ensure_directories()
    path = paths.raw_capture_dir(SOURCE, date) / FILENAME
    if not path.exists():
        raise FileNotFoundError(f"Missing Immich raw capture for {date}")
    raw_path = paths.relative_to_root(path)
    latest, _ = _observations(paths.raw_capture_signature(SOURCE, FILENAME))
    events = [
        _event(row, raw_path, date, number)
        for number, row in iter_jsonl(path)
        if latest.get(_key(row)) == (date, number)
        and not row["asset"].get("isTrashed")
        and row["asset"].get("fileCreatedAt")
    ]
    enrich_events_with_people(paths, events)
    artifact_path = write_artifact_metadata(paths, source=SOURCE, date=date, artifacts=[])
    return write_normalized_events(paths, date, events, merge_existing=True), artifact_path


def sync_immich_entities(paths: RecallPaths, *, date: str) -> tuple[int, int]:
    paths.ensure_directories()
    path = paths.raw_capture_dir(SOURCE, date) / FILENAME
    rows = read_jsonl(path)
    created_at = next((str(row["received_at"]) for row in rows if row.get("received_at")), "")
    created_at = created_at or f"{date}T00:00:00Z"
    identities: dict[str, dict[str, Any]] = {}
    aliases: dict[tuple[str, str], dict[str, Any]] = {}

    def identity(identity_id: str, kind: str, value: str, label: str) -> None:
        identities[identity_id] = {
            "identity_id": identity_id,
            "person_id": None,
            "source": SOURCE,
            "kind": kind,
            "value": value,
            "label": label,
            "is_primary": False,
            "status": "active",
            "valid_from": None,
            "valid_to": None,
            "created_at": created_at,
        }

    for row in rows:
        identity(
            owner_identity(row), "immich_user", row["asset"]["ownerId"], "Immich library owner"
        )
        for person in _named(row):
            identity_id = person_identity(row, person["id"])
            identity(identity_id, "immich_person", person["id"], "Immich person")
            name = person["name"]
            aliases[(identity_id, name)] = {
                "identity_alias_id": f"ialias_{_digest([identity_id, name, SOURCE], 20)}",
                "identity_id": identity_id,
                "value": name,
                "source": "immich_person_name",
                "created_at": created_at,
            }
    return (
        upsert_identities(paths, identities.values()),
        upsert_identity_aliases(paths, aliases.values()),
    )
