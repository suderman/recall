"""One ``photo`` event per described message photo, beside its message and never changing it."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any

from recall.connectors.message_photos.capture import FILENAME, SOURCE
from recall.entities.enrich import enrich_events_with_people
from recall.normalize.events import NormalizedEvent, RawReference
from recall.storage.jsonl import iter_jsonl, write_artifact_metadata, write_normalized_events
from recall.storage.paths import RecallPaths


@lru_cache(maxsize=4)
def _latest(signature: tuple[tuple[str, int, int], ...]) -> dict[str, tuple[str, int]]:
    latest = {}
    for name, _, _ in signature:
        path = Path(name)
        for number, row in iter_jsonl(path):
            latest[row["parent"]["artifact_id"]] = (path.parent.name, number)
    return latest


def _text(row: dict[str, Any]) -> str:
    image, library = row["image"], row.get("library") or {}
    parts = [f"Photo sent in {row['parent']['conversation_label'] or 'a conversation'}."]
    if image.get("local_time"):
        when = f"{image['local_time'][:10]} {image['local_time'][11:16]} local time"
        verb = "Taken" if image.get("camera") else "Dated"
        parts.append(f"{verb} {when}{' in ' + image['place'] if image.get('place') else ''}.")
    if library.get("people"):
        parts.append(f"People recognized by the author's library: {', '.join(library['people'])}.")
    if alike := (row.get("faces") or {}).get("people"):
        if not library.get("people"):
            parts.append(
                "People recognized by their faces, which can be wrong, from those named in the "
                f"author's library: {', '.join(alike)}."
            )
    if row.get("caption"):
        parts.append(f"Shows (described by a local model): {row['caption']['text']}")
    return " ".join(parts)


def normalize_message_photos_day(paths: RecallPaths, *, date: str) -> tuple[Path, Path]:
    paths.ensure_directories()
    path = paths.raw_capture_dir(SOURCE, date) / FILENAME
    if not path.exists():
        raise FileNotFoundError(f"Missing message photo capture for {date}")
    latest = _latest(paths.raw_capture_signature(SOURCE, FILENAME))
    events = []
    for number, row in iter_jsonl(path):
        parent = row["parent"]
        if row["status"] != "ok" or latest[parent["artifact_id"]] != (date, number):
            continue
        image, library = row["image"], row.get("library") or {}
        fragment = {
            "parent_event_id": parent["event_id"],
            "local_time": image.get("local_time"),
            "utc_offset": image.get("offset"),
            "place": image.get("place"),
            "camera": image.get("camera"),
            "people": library.get("people") or (row.get("faces") or {}).get("people"),
            "in_author_library": bool(library),
            "captioned": bool(row.get("caption")),
        }
        digest = hashlib.sha256(f"message-photo-v1:{parent['artifact_id']}".encode()).hexdigest()
        events.append(
            NormalizedEvent(
                event_id=f"evt_{digest[:20]}",
                source=SOURCE,
                account=row["account"],
                timestamp=parent["timestamp"],
                date=date,
                kind="photo",
                conversation_id=parent["conversation_id"],
                conversation_label=parent["conversation_label"],
                sender_identity_id=parent["sender_identity_id"],
                text=_text(row),
                raw_ref=RawReference(
                    source=SOURCE, path=paths.relative_to_root(path), locator={"line": number}
                ),
                raw_fragment={k: v for k, v in fragment.items() if v not in (None, [])},
                tags=["photo", SOURCE] + (["from_me"] if parent["from_me"] else []),
            )
        )
    enrich_events_with_people(paths, events)
    artifact_path = write_artifact_metadata(paths, source=SOURCE, date=date, artifacts=[])
    return write_normalized_events(paths, date, events, merge_existing=True), artifact_path


def sync_message_photos_entities(paths: RecallPaths, *, date: str) -> tuple[int, int]:
    """Senders are already BlueBubbles identities; photos add none."""
    return 0, 0
