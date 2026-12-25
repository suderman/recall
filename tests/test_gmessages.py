import sqlite3
from pathlib import Path

import recall.normalize.rebuild as replay
from recall.connectors.gmessages.capture import capture_gmessages
from recall.storage.jsonl import read_jsonl
from recall.storage.paths import RecallPaths

# Columns as gmcli's internal/store/schema.go creates them (v1, STRICT dropped).
SCHEMA = """
CREATE TABLE conversations (conversation_id TEXT PRIMARY KEY, source_platform TEXT DEFAULT 'gm',
  name TEXT DEFAULT '', is_group INTEGER DEFAULT 0, participants_json TEXT DEFAULT '[]',
  last_message_ts INTEGER DEFAULT 0, unread INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0,
  archived INTEGER DEFAULT 0, updated_at INTEGER NOT NULL);
CREATE TABLE messages (message_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
  source_platform TEXT DEFAULT 'gm', sender_id TEXT DEFAULT '', body TEXT,
  timestamp_ms INTEGER NOT NULL, status INTEGER DEFAULT 0, is_from_me INTEGER DEFAULT 0,
  media_id TEXT, mime_type TEXT, decryption_key BLOB, reactions_json TEXT, reply_to_id TEXT,
  raw_proto BLOB, updated_at INTEGER NOT NULL);
CREATE TABLE contacts (participant_id TEXT PRIMARY KEY, source_platform TEXT DEFAULT 'gm',
  contact_id TEXT DEFAULT '', name TEXT DEFAULT '', e164 TEXT DEFAULT '',
  formatted_number TEXT DEFAULT '', avatar_color TEXT DEFAULT '', is_me INTEGER DEFAULT 0,
  updated_at INTEGER NOT NULL);
"""
PARTICIPANTS = (
    '[{"id":"p1","name":"Casey Example","e164":"+14035550101","is_me":false},'
    '{"id":"me","name":"Me","e164":"+14035550100","is_me":true}]'
)
# 2026-03-31 18:00 and 18:05 America/Edmonton.
FIRST, SECOND = 1775001600000, 1775001900000


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "gmcli"
    store.mkdir()
    with sqlite3.connect(store / "gmcli.db") as db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO conversations (conversation_id, name, participants_json, updated_at)"
            " VALUES ('c1', 'Casey Example', ?, 1)",
            (PARTICIPANTS,),
        )
        db.execute(
            "INSERT INTO contacts (participant_id, name, e164, updated_at)"
            " VALUES ('p1', 'Casey Example', '+14035550101', 1)"
        )
        db.execute(
            "INSERT INTO messages (message_id, conversation_id, sender_id, body, timestamp_ms,"
            " decryption_key, raw_proto, updated_at)"
            " VALUES ('m1', 'c1', 'p1', 'Pick up at six?', ?, x'00ff', x'0102', 10)",
            (FIRST,),
        )
    return store


def _add_reply(store: Path) -> None:
    with sqlite3.connect(store / "gmcli.db") as db:
        db.execute(
            "INSERT INTO messages (message_id, conversation_id, sender_id, body, timestamp_ms,"
            " is_from_me, updated_at) VALUES ('m2', 'c1', 'me', 'Yes, see you then', ?, 1, 20)",
            (SECOND,),
        )


def test_capture_is_incremental_and_leaves_secrets_behind(tmp_path):
    store = _store(tmp_path)
    paths = RecallPaths.from_root(tmp_path / "archive")
    first = capture_gmessages(paths, store=store)
    assert (first.captured, first.cursor_before, first.cursor_after) == (1, None, 10)
    record = read_jsonl(first.path)[0]
    assert "decryption_key" not in record["message"] and "raw_proto" not in record["message"]
    assert record["sender"]["e164"] == "+14035550101"
    _add_reply(store)
    second = capture_gmessages(paths, store=store)
    # Inclusive cursor: m1 is observed again, m2 is new.
    assert (second.captured, second.cursor_after) == (2, 20)


def test_capture_progresses_through_tied_timestamps_and_later_messages(tmp_path):
    store = _store(tmp_path)
    _add_reply(store)
    with sqlite3.connect(store / "gmcli.db") as db:
        db.executemany(
            "INSERT INTO messages (message_id, conversation_id, timestamp_ms, updated_at)"
            " VALUES (?, 'c1', ?, 10)",
            [("m3", FIRST), ("m4", FIRST)],
        )
    paths = RecallPaths.from_root(tmp_path / "archive")
    first = capture_gmessages(paths, store=store, limit=2)
    assert first.has_more and first.captured == 2 and first.cursor_after == 10
    result = capture_gmessages(paths, store=store, limit=2)
    assert not result.has_more and result.captured == 2
    assert result.cursor_after == 20
    assert {row["message"]["message_id"] for row in read_jsonl(result.path)} == {
        "m1",
        "m2",
        "m3",
        "m4",
    }


def test_replay_normalizes_messages_and_phone_identities(tmp_path):
    store = _store(tmp_path)
    _add_reply(store)
    inputs = RecallPaths.from_root(tmp_path / "archive")
    capture_gmessages(inputs, store=store)
    capture_gmessages(inputs, store=store)
    output = RecallPaths.from_root(tmp_path / "replay")
    jobs = replay.rebuild_range(
        inputs,
        output,
        first="2026-03-31",
        last="2026-03-31",
        sources=["gmessages"],
        timezone_name="America/Edmonton",
    )
    assert [job["status"] for job in jobs] == ["success"]
    rows = read_jsonl(output.normalized_event_path("2026-03-31"))
    assert [row["text"] for row in rows] == ["Pick up at six?", "Yes, see you then"]
    casey, me = rows[0]["sender_identity_id"], rows[1]["sender_identity_id"]
    assert casey.startswith("ident_gmessages_phone_") and casey != me
    assert rows[1]["tags"] == ["message", "gmessages", "from_me", "direct"]
    assert set(rows[0]["participant_identity_ids"]) == {casey, me}
    assert rows[0]["raw_ref"]["locator"]["message_id"] == "m1"


def test_messages_from_the_account_owner_are_from_me_without_the_flag(tmp_path):
    # gmcli can leave is_from_me at 0 on the owner's own messages; the sender still says so.
    store = _store(tmp_path)
    with sqlite3.connect(store / "gmcli.db") as db:
        db.execute(
            "INSERT INTO messages (message_id, conversation_id, sender_id, body, timestamp_ms,"
            " status, is_from_me, updated_at)"
            " VALUES ('m3', 'c1', 'me', 'On my way', ?, 206, 0, 30)",
            (SECOND,),
        )
    inputs = RecallPaths.from_root(tmp_path / "archive")
    capture_gmessages(inputs, store=store)
    output = RecallPaths.from_root(tmp_path / "replay")
    replay.rebuild_range(
        inputs,
        output,
        first="2026-03-31",
        last="2026-03-31",
        sources=["gmessages"],
        timezone_name="America/Edmonton",
    )
    rows = read_jsonl(output.normalized_event_path("2026-03-31"))
    assert [row["text"] for row in rows] == ["Pick up at six?", "On my way"]
    assert rows[1]["tags"] == ["message", "gmessages", "from_me", "direct"]
    assert rows[0]["tags"] == ["message", "gmessages", "direct"]


def test_capture_command_records_people_in_the_archive(tmp_path):
    from typer.testing import CliRunner

    from recall.cli.main import app

    store = _store(tmp_path)
    root = tmp_path / "archive"
    result = CliRunner().invoke(
        app, ["capture", "gmessages", "--root", str(root), "--store", str(store)]
    )
    assert result.exit_code == 0, result.output
    assert "has_more=no" in result.output
    with sqlite3.connect(RecallPaths.from_root(root).database) as db:
        values = {value for (value,) in db.execute("select value from identities")}
    assert "+14035550101" in values
