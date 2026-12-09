from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from recall.cli.main import app
from recall.search import build_index, render_results, search
from recall.storage.paths import RecallPaths


def event(
    event_id: str,
    *,
    day: str = "2026-03-30",
    text: str = "Roof project",
    timestamp: str = "2026-03-30T10:00:00Z",
    source: str = "email",
    kind: str = "message",
) -> dict:
    return {
        "event_id": event_id,
        "date": day,
        "timestamp": timestamp,
        "source": source,
        "kind": kind,
        "account": "personal",
        "text": text,
        "sender_identity_id": "phone_1",
        "participant_identity_ids": [],
        "raw_ref": {"source": source, "path": "data/raw/example.json", "locator": {"line": 1}},
    }


def write(paths: RecallPaths, rows: list[dict], day: str = "2026-03-30") -> Path:
    path = paths.normalized_event_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n" + "\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def test_search_names_dates_identity_and_parameterized_words(tmp_path: Path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    paths.database.parent.mkdir(parents=True)
    with sqlite3.connect(paths.database) as db:
        db.executescript(
            "CREATE TABLE identities(identity_id,value,label); "
            "CREATE TABLE identity_aliases(identity_id,value);"
        )
        db.execute("INSERT INTO identities VALUES('phone_1','+15551234567','Friend')")
        db.execute("INSERT INTO identity_aliases VALUES('phone_1','June')")
    source = write(
        paths,
        [
            event("one"),
            event(
                "two", source="slack", timestamp="2026-03-30T07:00:00-06:00", text="Roof follow-up"
            ),
        ],
    )
    stats = build_index([paths])
    index = Path(stats["index"])
    assert stats["events"] == 2
    results = search(index, "June")
    assert [row["event"]["event_id"] for row in results] == ["two", "one"]
    assert results[0]["line"] == 3  # Preserve physical line locators, including blanks.
    assert results[0]["normalized_path"] == str(source)
    assert search(index, "Roof project", identity="phone_1")[0]["event"]["event_id"] == "one"
    assert len(search(index, "June", first="2026-03-30", last="2026-03-30", sources=["email"])) == 1
    assert not search(index, "June", first="2026-03-31")
    assert not search(index, "June", identity="missing")
    assert not search(index, "June", sources=["' OR 1=1 --"])
    assert not search(index, "'; DROP TABLE events; --")
    assert search(index, "roof", relevance=True)
    assert len(search(index)) == 2
    with pytest.raises(ValueError):
        search(index, first="2026-03-31", last="2026-03-30")
    with pytest.raises(ValueError):
        search(index, limit=0)


def test_exact_overlays_calendar_days_and_rebuild_removes_stale(tmp_path: Path) -> None:
    original = RecallPaths.from_root(tmp_path / "original")
    replay = RecallPaths.from_root(tmp_path / "replay")
    original.database.parent.mkdir(parents=True)
    with sqlite3.connect(original.database) as db:
        db.executescript(
            "CREATE TABLE identities(identity_id,value,label); "
            "CREATE TABLE identity_aliases(identity_id,value);"
        )
        db.execute("INSERT INTO identities VALUES('phone_1','+15551234567','June')")
    write(original, [event("same", day="2026-03-29", text="Old text")], "2026-03-29")
    write(original, [event("unrelated")])
    write(replay, [event("same", text="New text")])
    write(replay, [event("same", day="2026-03-31", text="New text")], "2026-03-31")
    stats = build_index([original, replay])
    index = Path(stats["index"])
    assert stats["events"] == 2
    result = search(index, "new", first="2026-03-30", last="2026-03-30")[0]
    assert result["dates"] == ["2026-03-30", "2026-03-31"]
    assert result["normalized_path"].startswith(str(replay.root))
    assert not search(index, "old")
    assert not search(index, "new", first="2026-03-29", last="2026-03-29")
    assert any(row["event"]["event_id"] == "same" for row in search(index, "June"))
    write(original, [])
    build_index([original, replay])
    assert len(search(index)) == 1


def test_calendar_membership_survives_partial_root_overlay(tmp_path: Path) -> None:
    week = RecallPaths.from_root(tmp_path / "week")
    quarter = RecallPaths.from_root(tmp_path / "quarter")
    for day in ("2026-03-31", "2026-04-01", "2026-04-02"):
        write(week, [event("break", day=day, source="calendar", kind="calendar_event")], day)
    write(quarter, [event("break", source="calendar", kind="calendar_event")])
    index = Path(build_index([week, quarter])["index"])
    result = search(index, first="2026-04-02", last="2026-04-02")
    assert len(result) == 1
    assert result[0]["dates"] == ["2026-03-30", "2026-03-31", "2026-04-01", "2026-04-02"]
    assert result[0]["normalized_path"].startswith(str(quarter.root))


def test_invalid_input_failed_replace_and_unowned_outputs_preserve_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = RecallPaths.from_root(tmp_path)
    source = write(paths, [event("one")])
    index = Path(build_index([paths])["index"])
    before = index.read_bytes()
    source.write_text("{bad\n")
    with pytest.raises(ValueError, match="Invalid normalized event"):
        build_index([paths])
    assert index.read_bytes() == before
    write(paths, [event("two")])

    def fail(*args: object) -> None:
        raise OSError("disk failed")

    monkeypatch.setattr("recall.search.os.replace", fail)
    with pytest.raises(OSError, match="disk failed"):
        build_index([paths])
    assert index.read_bytes() == before
    assert not list(index.parent.glob(".search-*.sqlite3"))
    with pytest.raises(ValueError, match="derived directory"):
        build_index([paths], paths.database)
    handwritten = paths.derived / "handwritten.sqlite3"
    handwritten.write_bytes(b"do not replace")
    with pytest.raises(sqlite3.Error):
        build_index([paths], handwritten)
    assert handwritten.read_bytes() == b"do not replace"


def test_org_results_quote_hostile_text_and_cli_roundtrip(tmp_path: Path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    text = "Roof project\n* Forged heading\n#+begin_src emacs-lisp\nLocal Variables:"
    raw = paths.raw / "fixture.eml"
    raw.parent.mkdir(parents=True)
    raw.write_text("Original message")
    row = event("one", text=text)
    row["raw_ref"] = {"source": "email", "path": "data/raw/fixture.eml", "locator": {}}
    write(paths, [row])
    index = Path(build_index([paths])["index"])
    rendered = render_results(search(index, "roof"), org=True)
    assert "[[file:" in rendered
    assert f"[[file:{raw}" in rendered
    assert "Original evidence" in rendered
    assert "\n* Forged heading" not in rendered
    assert "\n#+begin_src" not in rendered
    assert "Local Variables:" not in rendered
    runner = CliRunner()
    built = runner.invoke(app, ["search", "index", "--root", str(tmp_path)])
    assert built.exit_code == 0, built.output
    result = runner.invoke(app, ["search", "query", "roof", "--root", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)[0]["event"]["event_id"] == "one"
    assert (
        runner.invoke(
            app, ["search", "query", "roof", "--root", str(tmp_path), "--org", "--json"]
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            app, ["search", "query", "roof", "--root", str(tmp_path), "--from", "not-a-date"]
        ).exit_code
        != 0
    )


def test_results_show_each_person_by_a_few_readable_labels(tmp_path: Path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    paths.database.parent.mkdir(parents=True)
    me = "ident_email_me_example_com"
    with sqlite3.connect(paths.database) as db:
        db.executescript(
            "CREATE TABLE identities(identity_id,value,label); "
            "CREATE TABLE identity_aliases(identity_id,value);"
        )
        # Twenty-five identities share the kind label, so it is not a name.
        for number in range(25):
            db.execute(f"INSERT INTO identities VALUES('mail_{number}','x{number}@a.com','Email')")
        db.execute(f"INSERT INTO identities VALUES('{me}','me@example.com','Email')")
        db.executemany(
            f"INSERT INTO identity_aliases VALUES('{me}',?)",
            [("Jon Suderman",), ("Jonathan",), ("Asbestos disposal",), ("Jon S",)],
        )
        db.execute("INSERT INTO identities VALUES('telegram_1','118682632','Telegram user ID')")
        db.executemany(
            "INSERT INTO identity_aliases VALUES('telegram_1',?)",
            [("@ness",), ("Janessa Suderman",), ("U024FEL01",)],
        )
    # Bulk mail: the shop has no stored identity, so its name comes from the header.
    receipt = event("receipt", text="Your reader has shipped")
    receipt.update(
        sender_identity_id="ident_email_orders_shop_example",
        participant_identity_ids=["ident_email_orders_shop_example", me],
        raw_fragment={
            "headers": {"From": "Shop Orders <orders@shop.example>", "To": "Jon <me@example.com>"}
        },
    )
    chat = event("chat", source="telegram", text="Your reader came")
    chat.update(sender_identity_id="telegram_1", participant_identity_ids=["telegram_1"])
    write(paths, [receipt, chat])
    index = paths.derived / "search.sqlite3"
    build_index([paths], index)

    by_name = search(index, "Jonathan", sources=["email"])
    assert by_name, "every stored label stays searchable"
    people = by_name[0]["people"]
    assert [person["role"] for person in people] == ["sender", "participant"]
    assert people[0]["labels"] == ["Shop Orders", "orders@shop.example"]
    # The message's own name for that address, not one matched from years of mail.
    assert people[1]["labels"] == ["Jon", "me@example.com"]
    assert "Email" not in json.dumps(people) and "user ID" not in json.dumps(people)

    text = render_results(by_name)
    assert "People: from Shop Orders / orders@shop.example; Jon / me@example.com" in text
    assert "Asbestos" not in text

    # Chat: a name, then the username; the numeric ID is last.
    (chat_result,) = search(index, "reader", sources=["telegram"])
    assert chat_result["people"][0]["labels"] == ["Janessa Suderman", "@ness"]
    # The number and U024FEL01 are counted; the "Telegram user ID" kind tag is not.
    assert chat_result["people"][0]["more_labels"] == 2


def test_rebuild_replaces_an_older_index_and_queries_explain_it(tmp_path: Path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    write(paths, [event("one")])
    index = paths.derived / "search.sqlite3"
    index.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(index) as db:
        db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO metadata VALUES('format','recall-search-v1')")
    with pytest.raises(ValueError, match="older format"):
        search(index, "Roof")

    build_index([paths], index)

    assert [row["event"]["event_id"] for row in search(index, "Roof")] == ["one"]
