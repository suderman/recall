"""Normalize captured Google Messages and record their phone-number identities."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from recall.entities.enrich import enrich_events_with_people
from recall.entities.storage import upsert_identities, upsert_identity_aliases
from recall.normalize.events import NormalizedEvent, RawReference
from recall.normalize.reply_tags import automated_number, reply_tags
from recall.storage.jsonl import write_artifact_metadata, write_normalized_events
from recall.storage.paths import RecallPaths

SOURCE = "gmessages"
URL_PATTERN = re.compile(r'https?://[^\s)>"]+')


def _raw_path(paths: RecallPaths, date: str) -> Path:
    path = paths.raw_capture_dir(SOURCE, date) / "messages.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"Missing Google Messages raw capture for {date}")
    return path


def _rows(path: Path) -> list[dict[str, Any]]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip():
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid Google Messages raw JSON at {path}:{number}") from exc
            row["_line"] = number
            rows.append(row)
    return rows


def _digest(text: str, size: int) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:size]


def _identity(participant: dict[str, Any] | None) -> tuple[str, str, str] | None:
    """(identity_id, kind, value): the phone number when known, else gmcli's participant ID."""
    if not participant:
        return None
    phone = str(participant.get("e164") or "").strip()
    if phone:
        return f"ident_gmessages_phone_{_digest(phone, 16)}", "phone", phone
    participant_id = str(participant.get("id") or "").strip()
    if participant_id:
        return (
            f"ident_gmessages_participant_{_digest(participant_id, 16)}",
            "participant_id",
            (participant_id),
        )
    return None


def _participants(row: dict[str, Any]) -> list[dict[str, Any]]:
    people = [p for p in row["conversation"].get("participants") or [] if isinstance(p, dict)]
    if row.get("sender") and not any(p.get("id") == row["sender"].get("id") for p in people):
        people.append(row["sender"])
    return people


def _from_me(row: dict[str, Any]) -> bool:
    # gmcli leaves is_from_me at 0 on some of the author's own messages, such as ones
    # sent from another device, while still naming the sender as the account's own.
    return bool(row["message"].get("is_from_me")) or bool((row.get("sender") or {}).get("is_me"))


def _sender(row: dict[str, Any]) -> dict[str, Any] | None:
    if _from_me(row):
        return next((p for p in _participants(row) if p.get("is_me")), row.get("sender"))
    return row.get("sender")


def _reply_tags(row: dict[str, Any]) -> list[str]:
    message, conversation = row["message"], row["conversation"]
    me = {str(p.get("id")) for p in _participants(row) if p.get("is_me")}
    try:
        reactions = json.loads(message.get("reactions_json") or "[]") or []
    except json.JSONDecodeError:
        reactions = []
    reacted = any(
        me & {str(item) for item in reaction.get("participants") or []}
        for reaction in reactions
        if isinstance(reaction, dict)
    )
    sender = _sender(row) or {}
    return reply_tags(
        from_me=_from_me(row),
        direct=not conversation.get("is_group"),
        acknowledged=reacted,
        automated=automated_number(str(sender.get("e164") or sender.get("formatted_number") or "")),
    )


def _text(message: dict[str, Any]) -> str:
    body = str(message.get("body") or "")
    if message.get("media_id") and not body:
        return f"[attachment: {message.get('mime_type') or 'unknown type'}]"
    return body


def normalize_gmessages_day(paths: RecallPaths, *, date: str) -> tuple[Path, Path]:
    paths.ensure_directories()
    path = _raw_path(paths, date)
    raw_path = paths.relative_to_root(path)
    latest: dict[str, NormalizedEvent] = {}
    for row in _rows(path):
        message, conversation = row["message"], row["conversation"]
        account = str(row.get("account") or "personal")
        event_id = f"evt_{_digest(f'gmessages:{account}:{message["message_id"]}', 20)}"
        sender = _identity(_sender(row))
        participants = sorted({ident[0] for p in _participants(row) if (ident := _identity(p))})
        text = _text(message)
        timestamp = (
            datetime.fromtimestamp(int(message["timestamp_ms"]) / 1000, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        latest[event_id] = NormalizedEvent(
            event_id=event_id,
            source=SOURCE,
            account=account,
            timestamp=timestamp,
            date=date,
            kind="message",
            conversation_id=str(message["conversation_id"]),
            conversation_label=str(conversation.get("name") or message["conversation_id"]),
            thread_id=None,
            sender_identity_id=sender[0] if sender else None,
            participant_identity_ids=participants,
            text=text,
            source_urls=URL_PATTERN.findall(text),
            raw_ref=RawReference(
                source=SOURCE,
                path=raw_path,
                locator={"line": row["_line"], "message_id": str(message["message_id"])},
            ),
            tags=["message", SOURCE] + _reply_tags(row),
        )
    events = list(latest.values())
    enrich_events_with_people(paths, events)
    artifact_path = write_artifact_metadata(paths, source=SOURCE, date=date, artifacts=[])
    return write_normalized_events(paths, date, events, merge_existing=True), artifact_path


def sync_gmessages_entities(paths: RecallPaths, *, date: str) -> tuple[int, int]:
    paths.ensure_directories()
    rows = _rows(_raw_path(paths, date))
    created_at = next((str(row["received_at"]) for row in rows if row.get("received_at")), "")
    created_at = created_at or f"{date}T00:00:00Z"
    identities: dict[str, dict[str, Any]] = {}
    aliases: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        for participant in _participants(row):
            identity = _identity(participant)
            if identity is None:
                continue
            identity_id, kind, value = identity
            identities[identity_id] = {
                "identity_id": identity_id,
                "person_id": None,
                "source": SOURCE,
                "kind": kind,
                "value": value,
                "label": "Google Messages phone" if kind == "phone" else "Google Messages ID",
                "is_primary": False,
                "status": "active",
                "valid_from": None,
                "valid_to": None,
                "created_at": created_at,
            }
            name = str(participant.get("name") or "").strip()
            if name:
                aliases[(identity_id, name)] = {
                    "identity_alias_id": f"ialias_{_digest(f'{identity_id}:{name}:{SOURCE}', 20)}",
                    "identity_id": identity_id,
                    "value": name,
                    "source": "gmessages_contact_name",
                    "created_at": created_at,
                }
    return (
        upsert_identities(paths, identities.values()),
        upsert_identity_aliases(paths, aliases.values()),
    )
