from __future__ import annotations

import fcntl
import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Protocol

from recall.connectors.telegram.capture import parse_date, raw_capture_paths
from recall.connectors.telegram.config import is_allowed_telegram_chat
from recall.normalize.time import day_bounds, event_date
from recall.storage.jsonl import read_jsonl, write_jsonl, write_text_atomic
from recall.storage.paths import RecallPaths

FORMAT = "recall-telegram-history-v1"
CAPTURE_MODE = "tdlib-history"


class TelegramHistoryClient(Protocol):
    def load_all_chats(self, *, include_archive: bool = True) -> list[int]: ...

    def get_chat(self, chat_id: int) -> dict[str, Any] | None: ...

    def get_chat_history(
        self,
        chat_id: int,
        *,
        from_message_id: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...

    def enrich_message(self, message: dict[str, Any]) -> dict[str, Any]: ...


def _to_iso(unix_ts: int) -> str:
    return datetime.fromtimestamp(int(unix_ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _load_seen_keys(paths: RecallPaths, day: str) -> set[tuple[int, int]]:
    _, updates_path = raw_capture_paths(paths, day)
    if not updates_path.exists():
        return set()
    seen: set[tuple[int, int]] = set()
    for row in read_jsonl(updates_path):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        message = payload.get("message")
        if not isinstance(message, dict):
            message = payload
        chat_id = message.get("chat_id")
        message_id = message.get("id")
        if chat_id is not None and message_id is not None:
            seen.add((int(chat_id), int(message_id)))
    return seen


def _chat_type_name(chat: dict[str, Any] | None) -> str:
    if not isinstance(chat, dict):
        return ""
    chat_type = chat.get("type")
    if isinstance(chat_type, dict):
        return str(chat_type.get("@type") or "")
    return ""


def capture_telegram_history(
    output_paths: RecallPaths,
    *,
    client: TelegramHistoryClient,
    account: str,
    before: str | None = None,
    timezone_name: str = "UTC",
    chat_ids: list[int] | None = None,
    allowed_supergroup_chat_ids: tuple[int, ...] = (),
    page_limit: int = 100,
    include_archive: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Page backwards through Telegram cloud chat history via TDLib with per-chat checkpoints."""
    cutoff_ts: int | None = None
    if before is not None:
        parse_date(before)
        lower, _ = day_bounds(before, timezone_name)
        cutoff_ts = int(lower.timestamp())
    else:
        day_bounds("2026-01-01", timezone_name)  # Validate timezone.

    output_paths.ensure_directories()
    state_dir = output_paths.state / "backfill"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "telegram-history.lock"
    checkpoint_path = state_dir / "telegram-history.json"

    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                "Another Telegram history capture is running in this workspace"
            ) from exc

        if checkpoint_path.exists():
            state = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if (
                state.get("format") != FORMAT
                or state.get("account") != account
                or state.get("before") != before
                or state.get("timezone") != timezone_name
            ):
                raise ValueError("Incompatible Telegram history checkpoint in this workspace")
        else:
            state = {
                "format": FORMAT,
                "account": account,
                "before": before,
                "timezone": timezone_name,
                "chats": {},
            }

        def save_state() -> None:
            write_text_atomic(checkpoint_path, json.dumps(state, sort_keys=True) + "\n")

        target_chats = (
            [int(cid) for cid in chat_ids]
            if chat_ids
            else client.load_all_chats(include_archive=include_archive)
        )
        seen_by_day: dict[str, set[tuple[int, int]]] = {}

        def day_seen(day: str) -> set[tuple[int, int]]:
            if day not in seen_by_day:
                seen_by_day[day] = _load_seen_keys(output_paths, day)
            return seen_by_day[day]

        allowed_supergroups = set(allowed_supergroup_chat_ids)
        explicit_chats = bool(chat_ids)
        chats_state: dict[str, dict[str, Any]] = state["chats"]
        total_chats = len(target_chats)

        for index, chat_id in enumerate(target_chats, start=1):
            key = str(chat_id)
            entry = chats_state.get(key)
            if entry is not None and entry.get("status") in {
                "done",
                "skipped_secret",
                "skipped_supergroup",
            }:
                continue

            chat = client.get_chat(chat_id)
            title = str((chat or {}).get("title") or f"chat:{chat_id}")
            chat_type = _chat_type_name(chat)
            if chat_type == "chatTypeSecret":
                chats_state[key] = {
                    "status": "skipped_secret",
                    "title": title,
                    "type": chat_type,
                    "oldest_message_id": 0,
                    "messages_saved": 0,
                    "pages": 0,
                    "oldest_date": None,
                    "newest_date": None,
                }
                save_state()
                if progress_cb is not None:
                    progress_cb(f"[{index}/{total_chats}] {chat_id} ({title}): skipped secret chat")
                continue

            if not explicit_chats and not is_allowed_telegram_chat(
                chat, allowed_supergroup_chat_ids=allowed_supergroups, chat_id=chat_id
            ):
                chats_state[key] = {
                    "status": "skipped_supergroup",
                    "title": title,
                    "type": chat_type,
                    "oldest_message_id": 0,
                    "messages_saved": 0,
                    "pages": 0,
                    "oldest_date": None,
                    "newest_date": None,
                }
                save_state()
                if progress_cb is not None:
                    progress_cb(f"[{index}/{total_chats}] {chat_id} ({title}): skipped supergroup")
                continue

            if entry is None:
                entry = {
                    "status": "in_progress",
                    "title": title,
                    "type": chat_type,
                    "oldest_message_id": 0,
                    "messages_saved": 0,
                    "pages": 0,
                    "oldest_date": None,
                    "newest_date": None,
                }
                chats_state[key] = entry
                save_state()

            from_message_id = int(entry.get("oldest_message_id") or 0)
            while True:
                messages = client.get_chat_history(
                    chat_id, from_message_id=from_message_id, limit=page_limit
                )
                if not messages:
                    entry["status"] = "done"
                    save_state()
                    break

                by_day: dict[str, list[dict[str, Any]]] = {}
                min_id: int | None = None
                saved_in_page = 0
                for message in messages:
                    raw_msg_id = message.get("id")
                    if raw_msg_id is None:
                        continue
                    msg_id = int(raw_msg_id)
                    if min_id is None or msg_id < min_id:
                        min_id = msg_id
                    msg_date = message.get("date")
                    if msg_date is None:
                        continue
                    unix_ts = int(msg_date)
                    if cutoff_ts is not None and unix_ts >= cutoff_ts:
                        continue
                    timestamp = _to_iso(unix_ts)
                    day = event_date(timestamp, timezone_name)
                    seen = day_seen(day)
                    if (chat_id, msg_id) in seen:
                        continue
                    enriched = client.enrich_message(message)
                    envelope = {
                        "received_at": timestamp,
                        "source": "telegram",
                        "account": account,
                        "capture_mode": CAPTURE_MODE,
                        "update_type": "updateNewMessage",
                        "payload": enriched,
                    }
                    by_day.setdefault(day, []).append(envelope)
                    seen.add((chat_id, msg_id))
                    saved_in_page += 1
                    if entry["oldest_date"] is None or day < entry["oldest_date"]:
                        entry["oldest_date"] = day
                    if entry["newest_date"] is None or day > entry["newest_date"]:
                        entry["newest_date"] = day

                for day, envelopes in sorted(by_day.items()):
                    _, updates_path = raw_capture_paths(output_paths, day)
                    write_jsonl(updates_path, envelopes, append=True, durable=True)

                entry["pages"] = int(entry.get("pages") or 0) + 1
                entry["messages_saved"] = int(entry.get("messages_saved") or 0) + saved_in_page

                if min_id is None or (from_message_id != 0 and min_id >= from_message_id):
                    entry["status"] = "done"
                    save_state()
                    break

                from_message_id = min_id
                entry["oldest_message_id"] = from_message_id
                save_state()

            if progress_cb is not None:
                progress_cb(
                    f"[{index}/{total_chats}] {chat_id} ({entry['title']}): "
                    f"pages={entry['pages']} saved={entry['messages_saved']} "
                    f"range={entry['oldest_date'] or '-'}..{entry['newest_date'] or '-'}"
                )

        selected = {
            str(cid): chats_state[str(cid)] for cid in target_chats if str(cid) in chats_state
        }
        oldest_dates = [row["oldest_date"] for row in selected.values() if row.get("oldest_date")]
        newest_dates = [row["newest_date"] for row in selected.values() if row.get("newest_date")]
        return {
            "account": account,
            "before": before,
            "timezone": timezone_name,
            "chats_total": len(selected),
            "chats_done": sum(1 for row in selected.values() if row["status"] == "done"),
            "chats_skipped_secret": sum(
                1 for row in selected.values() if row["status"] == "skipped_secret"
            ),
            "chats_skipped_supergroup": sum(
                1 for row in selected.values() if row["status"] == "skipped_supergroup"
            ),
            "messages_saved": sum(int(row["messages_saved"]) for row in selected.values()),
            "pages": sum(int(row["pages"]) for row in selected.values()),
            "oldest_date": min(oldest_dates) if oldest_dates else None,
            "newest_date": max(newest_dates) if newest_dates else None,
            "chats": selected,
        }


def list_telegram_chats(
    client: TelegramHistoryClient,
    *,
    include_archive: bool = True,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for chat_id in client.load_all_chats(include_archive=include_archive):
        chat = client.get_chat(chat_id)
        rows.append(
            {
                "chat_id": chat_id,
                "title": str((chat or {}).get("title") or f"chat:{chat_id}"),
                "type": _chat_type_name(chat),
            }
        )
    return rows
