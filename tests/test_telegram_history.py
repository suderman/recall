from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from recall.connectors.telegram.capture import append_telegram_update
from recall.connectors.telegram.history import capture_telegram_history, list_telegram_chats
from recall.connectors.telegram.normalize import normalize_telegram_day
from recall.connectors.telegram.tdlib import TdlibAuthSettings, TdlibTelegramClient
from recall.normalize.rebuild import rebuild_range
from recall.storage.jsonl import read_jsonl
from recall.storage.paths import RecallPaths


class HistoryTdlibTransport:
    def __init__(
        self,
        *,
        chats: dict[int, dict[str, Any]],
        users: dict[int, dict[str, Any]],
        history: dict[int, list[dict[str, Any]]],
        archive_chat_ids: list[int] | None = None,
        page_size: int = 2,
        flood_wait_once: tuple[int, str] | None = None,
        fail_on_history_call: int | None = None,
        inject_live_update_on_call: dict[str, Any] | None = None,
    ) -> None:
        self.chats = chats
        self.users = users
        self.history = {
            cid: sorted(msgs, key=lambda m: int(m["id"]), reverse=True)
            for cid, msgs in history.items()
        }
        self.archive_chat_ids = set(archive_chat_ids or [])
        self.page_size = page_size
        self.flood_wait_once = flood_wait_once
        self.fail_on_history_call = fail_on_history_call
        self.inject_live_update_on_call = inject_live_update_on_call
        self.responses: list[dict[str, Any]] = []
        self.history_calls: list[tuple[int, int]] = []
        self._load_calls: dict[str, int] = {}
        self.closed = False

    def send(self, query: dict[str, Any]) -> None:
        qtype = str(query.get("@type") or "")
        extra = query.get("@extra")
        if qtype == "getAuthorizationState":
            self.responses.append(
                {
                    "@type": "updateAuthorizationState",
                    "authorization_state": {"@type": "authorizationStateReady"},
                }
            )
            return
        if qtype == "loadChats":
            list_type = str((query.get("chat_list") or {}).get("@type") or "chatListMain")
            count = self._load_calls.get(list_type, 0) + 1
            self._load_calls[list_type] = count
            if count == 1:
                self.responses.append({"@type": "ok", "@extra": extra})
            else:
                self.responses.append(
                    {"@type": "error", "code": 404, "message": "Not Found", "@extra": extra}
                )
            return
        if qtype == "getChats":
            list_type = str((query.get("chat_list") or {}).get("@type") or "chatListMain")
            if list_type == "chatListArchive":
                ids = [cid for cid in self.chats if cid in self.archive_chat_ids]
            else:
                ids = [cid for cid in self.chats if cid not in self.archive_chat_ids]
            self.responses.append(
                {"@type": "chats", "total_count": len(ids), "chat_ids": ids, "@extra": extra}
            )
            return
        if qtype == "getChat":
            chat_id = int(query["chat_id"])
            chat = self.chats.get(chat_id)
            if chat is None:
                self.responses.append(
                    {"@type": "error", "code": 400, "message": "Chat not found", "@extra": extra}
                )
            else:
                self.responses.append({**chat, "@extra": extra})
            return
        if qtype == "getUser":
            user_id = int(query["user_id"])
            user = self.users.get(user_id)
            if user is None:
                self.responses.append(
                    {"@type": "error", "code": 400, "message": "User not found", "@extra": extra}
                )
            else:
                self.responses.append({**user, "@extra": extra})
            return
        if qtype == "getChatHistory":
            chat_id = int(query["chat_id"])
            from_id = int(query["from_message_id"])
            self.history_calls.append((chat_id, from_id))
            if self.flood_wait_once is not None:
                code, message = self.flood_wait_once
                self.flood_wait_once = None
                self.responses.append(
                    {"@type": "error", "code": code, "message": message, "@extra": extra}
                )
                return
            if (
                self.fail_on_history_call is not None
                and len(self.history_calls) == self.fail_on_history_call
            ):
                raise RuntimeError("simulated TDLib disconnect")
            if self.inject_live_update_on_call is not None:
                self.responses.append(self.inject_live_update_on_call)
                self.inject_live_update_on_call = None
            all_msgs = self.history.get(chat_id, [])
            if from_id == 0:
                older = all_msgs
            else:
                older = [m for m in all_msgs if int(m["id"]) < from_id]
            page = older[: self.page_size]
            self.responses.append(
                {"@type": "messages", "total_count": len(page), "messages": page, "@extra": extra}
            )
            return
        raise AssertionError(f"Unexpected TDLib query: {query}")

    def receive(self, timeout: float) -> dict[str, Any] | None:
        del timeout
        if not self.responses:
            return None
        return self.responses.pop(0)

    def execute(self, query: dict[str, Any]) -> dict[str, Any] | None:
        del query
        return None

    def close(self) -> None:
        self.closed = True


def _settings(tmp_path: Path) -> TdlibAuthSettings:
    return TdlibAuthSettings(
        account="personal",
        api_id=123,
        api_hash="hash",
        phone_number="+15551234567",
        database_directory=tmp_path / "tdlib" / "personal" / "database",
        files_directory=tmp_path / "tdlib" / "personal" / "files",
    )


def _msg(
    chat_id: int, msg_id: int, unix_ts: int, user_id: int, text: str, outgoing: bool = False
) -> dict[str, Any]:
    return {
        "id": msg_id,
        "chat_id": chat_id,
        "date": unix_ts,
        "is_outgoing": outgoing,
        "sender_id": {"@type": "messageSenderUser", "user_id": user_id},
        "content": {"@type": "messageText", "text": {"text": text}},
    }


def test_telegram_history_pages_chats_skips_secret_handles_flood_wait_and_queues_live(
    tmp_path: Path,
) -> None:
    chats = {
        100: {
            "@type": "chat",
            "id": 100,
            "title": "Ness",
            "type": {"@type": "chatTypePrivate", "user_id": 42},
        },
        200: {
            "@type": "chat",
            "id": 200,
            "title": "Secret Chat",
            "type": {"@type": "chatTypeSecret", "secret_chat_id": 1, "user_id": 42},
        },
        300: {
            "@type": "chat",
            "id": 300,
            "title": "Archived Family",
            "type": {"@type": "chatTypeBasicGroup", "basic_group_id": 9},
        },
    }
    users = {
        42: {"@type": "user", "id": 42, "first_name": "Janessa", "last_name": "Suderman"},
        99: {"@type": "user", "id": 99, "first_name": "Jon", "last_name": "Suderman"},
    }
    # 2026-04-01 18:00 UTC = 1775066400; 2026-04-03 18:00 UTC = 1775239200 (after cutoff)
    # 2024-05-10 18:00 UTC = 1715364000
    history = {
        100: [
            _msg(100, 500, 1775239200, 42, "After cutoff"),
            _msg(100, 400, 1775066400, 42, "April 1 message"),
            _msg(100, 300, 1775066100, 99, "April 1 reply", outgoing=True),
            _msg(100, 200, 1715364000, 42, "Old 2024 message"),
        ],
        300: [
            _msg(300, 100, 1715364000, 42, "Archived chat 2024"),
        ],
    }
    live_update = {
        "@type": "updateNewMessage",
        "message": _msg(100, 999, 1775239500, 42, "Arrived while backfilling"),
    }
    sleeps: list[float] = []
    transport = HistoryTdlibTransport(
        chats=chats,
        users=users,
        history=history,
        archive_chat_ids=[300],
        page_size=2,
        flood_wait_once=(429, "Too Many Requests: retry after 7"),
        inject_live_update_on_call=live_update,
    )
    client = TdlibTelegramClient(
        transport=transport, settings=_settings(tmp_path), sleep_fn=sleeps.append
    )
    out = RecallPaths.from_root(tmp_path / "out")
    try:
        listed = list_telegram_chats(client)
        assert [row["chat_id"] for row in listed] == [100, 200, 300]
        summary = capture_telegram_history(
            out,
            client=client,
            account="personal",
            before="2026-04-02",
            timezone_name="America/Edmonton",
            page_limit=2,
        )
        # Live update that arrived mid-request was persisted to PendingUpdates
        pending_ids = client._pending.receipt_ids()
        assert len(pending_ids) == 1
    finally:
        client.close()

    assert sleeps == [7.0]
    assert summary["chats_done"] == 2
    assert summary["chats_skipped_secret"] == 1
    assert summary["messages_saved"] == 4
    assert summary["oldest_date"] == "2024-05-10"
    assert summary["newest_date"] == "2026-04-01"

    april1 = read_jsonl(out.raw_capture_dir("telegram", "2026-04-01") / "updates.jsonl")
    assert len(april1) == 2
    assert all(row["capture_mode"] == "tdlib-history" for row in april1)
    assert not out.raw_capture_dir("telegram", "2026-04-03").exists()

    may2024 = read_jsonl(out.raw_capture_dir("telegram", "2024-05-10") / "updates.jsonl")
    assert len(may2024) == 2


def test_telegram_history_resumes_mid_chat_and_avoids_duplicate_events_with_live(
    tmp_path: Path,
) -> None:
    chats = {
        100: {
            "@type": "chat",
            "id": 100,
            "title": "Ness",
            "type": {"@type": "chatTypePrivate", "user_id": 42},
        },
    }
    users = {
        42: {"@type": "user", "id": 42, "first_name": "Janessa", "last_name": "Suderman"},
    }
    # 2026-04-01 18:00 UTC = 1775066400
    msg_live = _msg(100, 400, 1775066400, 42, "Already captured live")
    msg_mid = _msg(100, 300, 1775066200, 42, "Middle message")
    msg_old = _msg(100, 200, 1775066000, 42, "Oldest message")
    history = {100: [msg_live, msg_mid, msg_old]}

    workspace = RecallPaths.from_root(tmp_path / "archive")
    # Seed a live capture record for msg_live (id=400)
    append_telegram_update(
        workspace,
        account="personal",
        payload={
            "@type": "updateNewMessage",
            "message": msg_live,
            "chat": chats[100],
            "users": [users[42]],
        },
        update_type="updateNewMessage",
        update_id=50,
        received_at="2026-04-01T18:00:00Z",
        capture_mode="tdlib-daemon",
    )

    # First run: fetches page 1 (400, 300), fails on page 2 (from_message_id=300)
    t1 = HistoryTdlibTransport(
        chats=chats, users=users, history=history, page_size=2, fail_on_history_call=2
    )
    c1 = TdlibTelegramClient(transport=t1, settings=_settings(tmp_path))
    try:
        with pytest.raises(RuntimeError, match="simulated TDLib disconnect"):
            capture_telegram_history(
                workspace,
                client=c1,
                account="personal",
                before="2026-04-02",
                timezone_name="America/Edmonton",
                page_limit=2,
            )
    finally:
        c1.close()
    assert t1.history_calls == [(100, 0), (100, 300)]

    # Resume: starts from message 300 (does NOT re-fetch from 0)
    t2 = HistoryTdlibTransport(chats=chats, users=users, history=history, page_size=2)
    c2 = TdlibTelegramClient(transport=t2, settings=_settings(tmp_path))
    try:
        summary = capture_telegram_history(
            workspace,
            client=c2,
            account="personal",
            before="2026-04-02",
            timezone_name="America/Edmonton",
            page_limit=2,
        )
    finally:
        c2.close()
    assert t2.history_calls == [(100, 300), (100, 200)]
    assert summary["chats_done"] == 1
    assert summary["messages_saved"] == 2  # 300 + 200; 400 already existed live

    # Normalize & replay: exactly 3 unique events, zero duplicates
    event_path, _ = normalize_telegram_day(workspace, date="2026-04-01")
    events = read_jsonl(event_path)
    assert len(events) == 3
    assert len({e["event_id"] for e in events}) == 3

    replay_out = RecallPaths.from_root(tmp_path / "replay")
    jobs = rebuild_range(
        workspace,
        replay_out,
        first="2026-04-01",
        last="2026-04-01",
        sources=["telegram"],
        timezone_name="America/Edmonton",
        account="personal",
    )
    assert jobs[0]["status"] == "success" and jobs[0]["event_count"] == 3
    # Verify JSON checkpoint exists and records done
    ckpt = json.loads((workspace.state / "backfill" / "telegram-history.json").read_text())
    assert ckpt["chats"]["100"]["status"] == "done"


def test_telegram_supergroups_require_whitelist_across_normalize_entities_history_and_rebuild(
    tmp_path: Path,
) -> None:
    import sqlite3

    from recall.connectors.telegram.entities import sync_telegram_entities

    chats = {
        100: {
            "@type": "chat",
            "id": 100,
            "title": "Ness",
            "type": {"@type": "chatTypePrivate", "user_id": 42},
        },
        -200: {
            "@type": "chat",
            "id": -200,
            "title": "Family",
            "type": {"@type": "chatTypeBasicGroup", "basic_group_id": 2},
        },
        -1001299: {
            "@type": "chat",
            "id": -1001299,
            "title": "GrapheneOS",
            "type": {"@type": "chatTypeSupergroup", "is_channel": False},
        },
        -1009999: {
            "@type": "chat",
            "id": -1009999,
            "title": "Allowed Supergroup",
            "type": {"@type": "chatTypeSupergroup", "is_channel": True},
        },
    }
    users = {
        42: {"@type": "user", "id": 42, "first_name": "Janessa", "last_name": "Suderman"},
        777: {"@type": "user", "id": 777, "first_name": "Stranger", "last_name": "Forum"},
    }
    unix_ts = 1775066400  # 2026-04-01 18:00 UTC
    history = {
        100: [_msg(100, 10, unix_ts, 42, "DM hello")],
        -200: [_msg(-200, 20, unix_ts, 42, "Family hello")],
        -1001299: [_msg(-1001299, 30, unix_ts, 777, "Public forum noise")],
        -1009999: [_msg(-1009999, 40, unix_ts, 777, "Channel post")],
    }

    # 1. History capture skips both supergroups when whitelist is empty
    t_hist = HistoryTdlibTransport(chats=chats, users=users, history=history)
    c_hist = TdlibTelegramClient(transport=t_hist, settings=_settings(tmp_path))
    hist_out = RecallPaths.from_root(tmp_path / "hist-out")
    try:
        summary = capture_telegram_history(
            hist_out,
            client=c_hist,
            account="personal",
            before="2026-04-02",
            timezone_name="America/Edmonton",
        )
    finally:
        c_hist.close()
    assert summary["chats_done"] == 2
    assert summary["chats_skipped_supergroup"] == 2
    assert summary["messages_saved"] == 2

    # 2. Live raw capture with all 4 chats: normalize/entities/rebuild drop supergroups by default
    workspace = RecallPaths.from_root(tmp_path / "archive")
    for idx, (cid, msgs) in enumerate(history.items(), start=1):
        uid = msgs[0]["sender_id"]["user_id"]
        append_telegram_update(
            workspace,
            account="personal",
            payload={
                "@type": "updateNewMessage",
                "message": msgs[0],
                "chat": chats[cid],
                "users": [users[uid]],
            },
            update_type="updateNewMessage",
            update_id=idx,
            received_at="2026-04-01T18:00:00Z",
            capture_mode="tdlib-daemon",
        )

    sync_telegram_entities(workspace, date="2026-04-01")
    with sqlite3.connect(workspace.database) as conn:
        user_ids = {
            row[0]
            for row in conn.execute(
                "SELECT value FROM identities WHERE source='telegram' AND kind='user_id'"
            ).fetchall()
        }
    assert user_ids == {"42"}  # Stranger 777 from supergroup not synced

    replay_out = RecallPaths.from_root(tmp_path / "replay")
    jobs = rebuild_range(
        workspace,
        replay_out,
        first="2026-04-01",
        last="2026-04-01",
        sources=["telegram"],
        timezone_name="America/Edmonton",
        account="personal",
    )
    assert jobs[0]["status"] == "success" and jobs[0]["event_count"] == 2
    events = read_jsonl(replay_out.normalized_event_path("2026-04-01"))
    assert {e["conversation_id"] for e in events} == {"100", "-200"}

    # 3. Whitelisting -1009999 in telegram.toml invalidates rebuild cache and includes only it
    workspace.sources_config.mkdir(parents=True, exist_ok=True)
    (workspace.sources_config / "telegram.toml").write_text(
        'account = "personal"\nallowed_supergroup_chat_ids = [-1009999]\n',
        encoding="utf-8",
    )
    jobs2 = rebuild_range(
        workspace,
        replay_out,
        first="2026-04-01",
        last="2026-04-01",
        sources=["telegram"],
        timezone_name="America/Edmonton",
        account="personal",
    )
    assert jobs2[0]["status"] == "success" and jobs2[0]["event_count"] == 3
    events2 = read_jsonl(replay_out.normalized_event_path("2026-04-01"))
    assert {e["conversation_id"] for e in events2} == {"100", "-200", "-1009999"}
