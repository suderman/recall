from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from recall.cli.main import app
from recall.connectors.bluebubbles.capture import append_bluebubbles_event
from recall.connectors.bluebubbles.importer import import_bluebubbles_export
from recall.dedupe import inspect_overlaps
from recall.storage.jsonl import write_jsonl
from recall.storage.paths import RecallPaths

runner = CliRunner()


def snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_overlaps_reports_bluebubbles_live_import_observations_without_writes(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    message = {"guid": "msg-1", "chatGuid": "chat-1", "text": "original"}
    raw = paths.raw_capture_dir("bluebubbles", "2026-03-31") / "events.jsonl"
    write_jsonl(
        raw,
        [
            {
                "source": "bluebubbles",
                "account": "personal",
                "capture_mode": "webhook",
                "event_type": "new-message",
                "payload": {"data": message},
            },
            {
                "source": "bluebubbles",
                "account": "personal",
                "capture_mode": "import",
                "import_id": "export-1",
                "event_type": "historical-message",
                "payload": {"data": {**message, "text": "edited"}},
            },
        ],
    )
    before = snapshot(tmp_path)

    result = runner.invoke(app, ["events", "overlaps", "--root", str(tmp_path)])

    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["read_only"] is True
    assert report["records_scanned"] == 2
    assert report["message_observations"] == 2
    assert len(report["groups"]) == 1
    group = report["groups"][0]
    assert group["reason"] == "same_source_message_id"
    assert group["key"] == {
        "source": "bluebubbles",
        "account": "personal",
        "namespace": "native",
        "conversation_id": "chat-1",
        "message_id": "msg-1",
    }
    assert group["payload_variants"] == 2
    assert [r["raw_ref"]["locator"]["line"] for r in group["observations"]] == [1, 2]
    assert [r["capture_mode"] for r in group["observations"]] == ["webhook", "import"]
    assert group["observations"][1]["import_id"] == "export-1"
    for n, observation in enumerate(group["observations"]):
        assert observation["raw_ref"]["path"] == paths.relative_to_root(raw)
        row = json.loads(raw.read_text().splitlines()[n])
        digest = hashlib.sha256(
            json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        assert observation["record_sha256"] == digest
    assert snapshot(tmp_path) == before
    repeat = runner.invoke(app, ["events", "overlaps", "--root", str(tmp_path)])
    assert repeat.exit_code == 0 and repeat.stdout == result.stdout


@pytest.mark.parametrize(
    "record",
    [
        [],
        {"payload": [1]},
        {"payload": {"message": [1]}},
    ],
)
def test_overlaps_rejects_invalid_envelope_shape_with_physical_line(tmp_path, record) -> None:
    raw = RecallPaths.from_root(tmp_path).raw_capture_dir("telegram", "2026-03-31")
    raw.mkdir(parents=True)
    path = raw / "updates.jsonl"
    path.write_text("\n" + json.dumps(record) + "\n", encoding="utf-8")
    before = snapshot(tmp_path)

    result = runner.invoke(app, ["events", "overlaps", "--root", str(tmp_path)])

    assert result.exit_code == 2, result.output
    with pytest.raises(ValueError) as error:
        inspect_overlaps(RecallPaths.from_root(tmp_path), sources=["telegram"])
    assert str(error.value).endswith(f"{path}:2")
    assert snapshot(tmp_path) == before


def telegram_row(**fields) -> dict:
    return {
        "source": "telegram",
        "account": "personal",
        "capture_mode": "stream",
        "payload": {
            "message": {
                "chat_id": 5,
                "id": 6,
                "content": {"@type": "messageText", "text": {"text": "same text"}},
            }
        },
        **fields,
    }


def test_overlaps_keeps_telegram_accounts_and_conversations_separate(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    native = telegram_row()
    other_chat = telegram_row()
    other_chat["payload"]["message"]["chat_id"] = 7
    rows = [
        native,
        native,
        telegram_row(account="work"),
        other_chat,
        {"account": "personal", "payload": {"@type": "updateUser", "id": 6}},
    ]
    write_jsonl(paths.raw_capture_dir("telegram", "2026-03-31") / "updates.jsonl", rows)

    report = inspect_overlaps(paths, sources=["telegram"])

    assert report["records_scanned"] == 5
    assert report["message_observations"] == 4
    assert report["non_message_records"] == 1
    assert len(report["groups"]) == 1
    assert report["groups"][0]["key"]["namespace"] == "native"
    assert len(report["groups"][0]["observations"]) == 2
    assert report["groups"][0]["reason"] == "same_source_message_id"
    assert report["unidentified_messages"] == []
    work = inspect_overlaps(paths, sources=["telegram"], account="work")
    assert work["records_scanned"] == 1 and work["message_observations"] == 1
    assert work["groups"] == [] and work["unidentified_messages"] == []


@pytest.mark.parametrize("message_id", [None, 0, "0", True, False, ""])
def test_overlaps_does_not_infer_missing_message_ids_from_text(tmp_path, message_id) -> None:
    paths = RecallPaths.from_root(tmp_path)
    row = telegram_row()
    row["payload"]["message"]["id"] = message_id
    write_jsonl(paths.raw_capture_dir("telegram", "2026-03-31") / "updates.jsonl", [row, row])

    report = inspect_overlaps(paths, sources=["telegram"])

    assert report["groups"] == []
    assert len(report["unidentified_messages"]) == 2
    assert all(r["reason"] == "missing_source_message_key" for r in report["unidentified_messages"])


def test_overlaps_retains_physical_lines_across_receipt_days(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    for day, blanks in [("2026-03-31", 1), ("2026-04-01", 2)]:
        raw = paths.raw_capture_dir("telegram", day) / "updates.jsonl"
        raw.parent.mkdir(parents=True)
        raw.write_text("\n" * blanks + json.dumps(telegram_row()) + "\n", encoding="utf-8")

    report = inspect_overlaps(paths, sources=["telegram"])

    refs = [r["raw_ref"] for r in report["groups"][0]["observations"]]
    assert [r["locator"]["line"] for r in refs] == [2, 3]
    assert refs[0]["path"] != refs[1]["path"]


def test_overlaps_empty_workspace_does_not_initialize_storage(tmp_path) -> None:
    root = tmp_path / "absent"

    result = runner.invoke(app, ["events", "overlaps", "--root", str(root)])

    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["records_scanned"] == 0 and report["groups"] == []
    assert not root.exists()


@pytest.mark.parametrize("sources", [["slack"], ["telegram", "telegram"], []])
def test_overlaps_rejects_unsupported_or_duplicate_sources(tmp_path, sources) -> None:
    with pytest.raises(ValueError, match="Choose distinct sources"):
        inspect_overlaps(RecallPaths.from_root(tmp_path), sources=sources)


def test_overlaps_uses_actual_bluebubbles_imported_guid_and_chat(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path / "archive")
    message = {
        "guid": "message-native-1",
        "chats": [{"guid": "chat-native-1"}],
        "dateCreated": 1774990800000,
        "text": "original",
    }
    append_bluebubbles_event(
        paths,
        account="personal",
        payload={"type": "new-message", "data": message},
        received_at="2026-03-31T21:00:00Z",
    )
    bundle = tmp_path / "export"
    bundle.mkdir()
    (bundle / "manifest.json").write_text('{"export_id":"bundle-one"}', encoding="utf-8")
    write_jsonl(bundle / "messages.jsonl", [{**message, "text": "edited"}])
    imported = import_bluebubbles_export(paths, export_path=bundle, account="personal")
    before = snapshot(tmp_path)

    report = inspect_overlaps(paths, sources=["bluebubbles"])

    assert imported.messages_imported == 1
    assert len(report["groups"]) == 1
    group = report["groups"][0]
    assert group["key"]["message_id"] == "message-native-1"
    assert group["key"]["conversation_id"] == "chat-native-1"
    assert group["payload_variants"] == 2
    assert group["observations"][1]["import_id"] == imported.import_id
    assert snapshot(tmp_path) == before
