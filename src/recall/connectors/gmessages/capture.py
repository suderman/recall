"""Copy new and changed messages from gmcli's SQLite archive into raw evidence.

gmcli (https://github.com/fdsouvenir/gmcli) keeps the paired session and writes
``gmcli.db``. Recall only reads it. Decryption keys and raw protobufs stay behind.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from recall.normalize.time import local_date_for_timestamp
from recall.storage.jsonl import write_jsonl
from recall.storage.paths import RecallPaths
from recall.storage.state import get_connector_cursor, set_connector_cursor

SOURCE = "gmessages"
CURSOR_KEY = "last_updated_at"
MESSAGE_COLUMNS = (
    "message_id",
    "conversation_id",
    "sender_id",
    "body",
    "timestamp_ms",
    "status",
    "is_from_me",
    "media_id",
    "mime_type",
    "reactions_json",
    "reply_to_id",
    "updated_at",
)


@dataclass(frozen=True, slots=True)
class GMessagesCaptureResult:
    captured: int
    path: Path | None
    cursor_before: int | None
    cursor_after: int | None
    has_more: bool = False


def default_store() -> Path:
    if os.getenv("GMCLI_STORE"):
        return Path(os.environ["GMCLI_STORE"]).expanduser()
    state = os.getenv("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "gmcli"


def _connect(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise FileNotFoundError(f"No gmcli archive at {database}; run 'gmcli auth' then sync")
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _json_list(value: str | None) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def capture_gmessages(
    paths: RecallPaths, *, store: Path, account: str = "personal", limit: int = 50_000
) -> GMessagesCaptureResult:
    """Append messages whose gmcli row changed since the saved cursor.

    Resume a full page after its last (updated_at, message_id) pair. Once caught up,
    reread the last millisecond to include late writes with the same timestamp.
    """
    if limit < 1:
        raise ValueError("Google Messages capture limit must be positive")
    paths.ensure_directories()
    saved = get_connector_cursor(paths, source=SOURCE, account=account, cursor_key=CURSOR_KEY)
    timestamp, paged, last_id = (saved.cursor_value if saved else "").partition(":")
    before = int(timestamp) if saved else None
    received_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with closing(_connect(store / "gmcli.db")) as connection:
        connection.execute("BEGIN")
        comparison = ">" if paged else ">="
        rows = connection.execute(
            f"SELECT {', '.join(MESSAGE_COLUMNS)} FROM messages "
            f"WHERE (updated_at, message_id) {comparison} (?, ?) "
            "ORDER BY updated_at, message_id LIMIT ?",
            (before or 0, last_id, limit + 1),
        ).fetchall()
        if not rows:
            return GMessagesCaptureResult(0, None, before, before)
        more = len(rows) > limit
        if more:
            rows.pop()
        conversations = {
            row["conversation_id"]: row
            for row in connection.execute(
                "SELECT conversation_id, name, is_group, participants_json FROM conversations"
            )
        }
        contacts = {
            row["participant_id"]: row
            for row in connection.execute(
                "SELECT participant_id, name, e164, formatted_number, is_me FROM contacts"
            )
        }
    records = []
    for row in rows:
        message = dict(row)
        conversation = conversations.get(message["conversation_id"])
        participants = _json_list(conversation["participants_json"]) if conversation else []
        participants = [p for p in participants if isinstance(p, dict)]
        sender = next((p for p in participants if p.get("id") == message["sender_id"]), None)
        contact = contacts.get(message["sender_id"])
        if contact is not None:
            sender = {
                "id": contact["participant_id"],
                "name": contact["name"] or (sender or {}).get("name", ""),
                "e164": contact["e164"] or (sender or {}).get("e164", ""),
                "formatted_number": contact["formatted_number"],
                "is_me": bool(contact["is_me"]),
            }
        records.append(
            {
                "source": SOURCE,
                "account": account,
                "capture_mode": "gmcli",
                "received_at": received_at,
                "message": message,
                "conversation": {
                    "conversation_id": message["conversation_id"],
                    "name": conversation["name"] if conversation else "",
                    "is_group": bool(conversation["is_group"]) if conversation else False,
                    "participants": participants,
                },
                "sender": sender,
            }
        )
    path = paths.raw_capture_dir(SOURCE, local_date_for_timestamp(received_at)) / "messages.jsonl"
    write_jsonl(path, records, append=True, durable=True)
    after = int(rows[-1]["updated_at"])
    cursor = f"{after}:{rows[-1]['message_id']}" if more else str(after)
    set_connector_cursor(
        paths, source=SOURCE, account=account, cursor_key=CURSOR_KEY, cursor_value=cursor
    )
    return GMessagesCaptureResult(len(records), path, before, after, has_more=more)
