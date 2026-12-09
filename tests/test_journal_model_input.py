import json

import pytest
from test_journals import DAY, TZ, workspace

from recall.storage.jsonl import read_jsonl, write_jsonl
from recall.synthesize import journal


def packet(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = read_jsonl(paths.normalized_event_path(DAY))
    rows[0].update(
        text="Current reply.\nOn Tuesday Pat wrote:\n> Earlier request, not today's completion.",
        sender_identity_id="ident_example",
        source_urls=["https://example.org/?tracking=PRIVATE_TRANSPORT"],
        raw_ref={"path": "PRIVATE_PHYSICAL_PATH", "locator": {"message_id": "fixture"}},
        raw_fragment={"subject": "Useful subject", "headers": {"From": "Example"}},
        tags=["email"],
    )
    write_jsonl(paths.normalized_event_path(DAY), rows)
    return journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)


def test_versioned_view_keeps_full_text_attribution_and_citation_ids(tmp_path):
    directory = packet(tmp_path)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in directory.iterdir()}
    text, summary = journal.model_input(directory)
    view = json.loads(text)
    assert view["format"] == "recall-journal-model-input-v1"
    assert summary["events"] == summary["source_events"] == 2
    assert summary["bytes"] == len(text.encode()) <= summary["max_bytes"]
    assert view["omitted_event_ids"] == []
    assert view["omitted_event_fields"] == ["raw_ref", "source_urls"]
    assert "PRIVATE_TRANSPORT" not in text and "PRIVATE_PHYSICAL_PATH" not in text
    assert view["allowed_citation_markers"] == ["[fn:evt_break]", "[fn:evt_mail]"]
    originals = {row["event_id"]: row for row in journal._load_packet(directory)[1]}
    for row in view["events"]:
        assert row == {
            key: value
            for key, value in originals[row["event_id"]].items()
            if key not in {"raw_ref", "source_urls"}
        }
    assert "Earlier request" in text and "Useful subject" in text
    assert journal.model_input(directory) == (text, summary)
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in directory.iterdir()
    } == before


def test_selection_is_explicit_and_never_silently_drops_or_reorders(tmp_path):
    directory = packet(tmp_path)
    text, summary = journal.model_input(directory, event_ids=["evt_mail"])
    view = json.loads(text)
    assert [row["event_id"] for row in view["events"]] == ["evt_mail"]
    assert view["omitted_event_ids"] == ["evt_break"]
    assert view["allowed_citation_markers"] == ["[fn:evt_mail]"]
    assert summary["omitted_events"] == 1
    for values in (["unknown"], ["evt_mail", "evt_mail"]):
        with pytest.raises(ValueError, match="event"):
            journal.model_input(directory, event_ids=values)


def test_budget_uses_encoded_bytes_and_rejects_instead_of_truncating(tmp_path):
    directory = packet(tmp_path)
    text, summary = journal.model_input(directory)
    with pytest.raises(ValueError, match="budget"):
        journal.model_input(directory, max_bytes=summary["bytes"] - 1)
    assert journal.model_input(directory, max_bytes=summary["bytes"])[0] == text
    for value in (0, -1, True):
        with pytest.raises(ValueError, match="budget"):
            journal.model_input(directory, max_bytes=value)


def test_corrupt_packet_refuses_view(tmp_path):
    directory = packet(tmp_path)
    (directory / "events.jsonl").write_text("changed\n")
    with pytest.raises(ValueError, match="changed"):
        journal.model_input(directory)


def test_packet_drift_during_projection_refuses_view(tmp_path, monkeypatch):
    directory = packet(tmp_path)
    original = journal._json

    def drift(value):
        result = original(value)
        with (directory / "prompt.org").open("a") as handle:
            handle.write("changed")
        return result

    monkeypatch.setattr(journal, "_json", drift)
    with pytest.raises(ValueError, match="changed during"):
        journal.model_input(directory)
