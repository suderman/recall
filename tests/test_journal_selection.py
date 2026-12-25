import pytest
from test_journals import DAY, TZ, workspace

from recall.storage.jsonl import read_jsonl, write_jsonl
from recall.synthesize import journal
from recall.synthesize.selection import RULE, default_selection


def _email(event_id, hour, tags, text="Short note."):
    return {
        "event_id": event_id,
        "date": DAY,
        "source": "email",
        "kind": "email",
        "timestamp": f"2026-03-30T{hour:02d}:00:00-06:00",
        "text": text,
        "raw_ref": None,
        "tags": ["email", *tags],
    }


def packet(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = read_jsonl(paths.normalized_event_path(DAY))
    rows += [
        _email("evt_news", 9, ["bulk", "marketing", "non_conversational"]),
        _email("evt_receipt", 10, ["automated", "transactional", "non_conversational"]),
        _email("evt_blank", 11, ["conversation_candidate", "empty_body"], text=""),
        _email("evt_thread", 12, ["conversation_candidate"], text="Long history. " * 400),
        _email("evt_reply", 13, ["conversation_candidate"]),
        _email(
            "evt_secret",
            14,
            ["conversation_candidate"],
            text="Staging login below.\n> Password = 2cH8x0Q9vLm4TzR7wPe1KsY3",
        ),
        _email("evt_reset", 15, ["conversation_candidate"], text="I reset my password today."),
    ]
    write_jsonl(paths.normalized_event_path(DAY), rows)
    return journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)


def test_default_rule_drops_bulk_and_automated_mail_and_keeps_the_rest(tmp_path):
    directory = packet(tmp_path)

    selected, omitted = default_selection(directory, max_bytes=1024 * 1024)

    assert selected == ["evt_break", "evt_thread", "evt_reply", "evt_reset", "evt_mail"]
    assert omitted == {
        "evt_blank": "email:empty_body",
        "evt_news": "email:bulk",
        "evt_receipt": "email:automated",
        "evt_secret": "credential_like",
    }


def test_default_rule_drops_largest_email_first_to_fit_the_budget(tmp_path):
    directory = packet(tmp_path)
    _, full = journal.model_input(
        directory,
        event_ids=["evt_break", "evt_mail", "evt_reply", "evt_thread"],
        max_bytes=1024 * 1024,
    )

    selected, omitted = default_selection(directory, max_bytes=full["bytes"] - 1)

    assert selected == ["evt_break", "evt_reply", "evt_reset", "evt_mail"]
    assert omitted["evt_thread"] == "over_budget"
    assert journal.model_input(directory, event_ids=selected, max_bytes=full["bytes"] - 1)


def test_default_rule_drops_non_email_only_after_all_email(tmp_path):
    directory = packet(tmp_path)
    _, only_break = journal.model_input(directory, event_ids=["evt_break"], max_bytes=10**9)

    selected, omitted = default_selection(directory, max_bytes=only_break["bytes"])

    assert selected == ["evt_break"]
    assert {omitted[key] for key in ("evt_thread", "evt_reply", "evt_reset")} == {"over_budget"}


def test_default_rule_fails_only_when_nothing_fits(tmp_path):
    directory = packet(tmp_path)

    with pytest.raises(ValueError, match="budget"):
        default_selection(directory, max_bytes=200)


def test_build_applies_the_default_rule_per_day_and_records_it(tmp_path, monkeypatch):
    from pathlib import Path

    from test_journals import runner_config

    from recall.synthesize import generate

    directory = packet(tmp_path)
    paths = journal.RecallPaths.from_root(tmp_path / "inputs")
    calls = []

    def run(prompt, model, policy, budget):
        calls.append(prompt)
        return "I replied.[fn:evt_reply]", {"tools_enabled": False, "responseId": "fixture"}

    monkeypatch.setattr(generate, "run_pi", run)

    def build(**options):
        return generate.build_journals(
            paths,
            first=DAY,
            last=DAY,
            author="Example",
            timezone_name=TZ,
            output=tmp_path / "journal",
            select="default",
            **runner_config(tmp_path),
            **options,
        )[0]

    result = build()

    assert result["status"] == "generated" and len(calls) == 1
    assert "Short note." in calls[0] and "evt_news" not in calls[0].split("omitted_event_ids")[0]
    record, _ = generate._read_revision(Path(result["revision"]))
    metadata = record["generation_options"]["model_input"]
    assert metadata["selection"] == {
        "rule": RULE,
        "omitted": {
            "evt_blank": "email:empty_body",
            "evt_news": "email:bulk",
            "evt_receipt": "email:automated",
            "evt_secret": "credential_like",
        },
    }
    assert metadata["request_bytes"] <= metadata["max_request_bytes"]
    assert build()["status"] == "cached" and len(calls) == 1
    assert directory.exists()


def test_build_fits_the_assembled_request_not_just_the_view(tmp_path, monkeypatch):
    from pathlib import Path

    from test_journals import runner_config

    from recall.synthesize import generate

    packet(tmp_path)
    paths = journal.RecallPaths.from_root(tmp_path / "inputs")
    monkeypatch.setattr(
        generate,
        "run_pi",
        lambda *_: ("I replied.[fn:evt_reply]", {"tools_enabled": False}),
    )
    view, _ = journal.model_input(
        journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ),
        event_ids=["evt_break", "evt_thread", "evt_reply", "evt_reset", "evt_mail"],
        max_bytes=10**7,
    )
    # A budget the bare view fits but the full request (wrapper plus system) does not.
    budget = len(view.encode()) + 10

    result = generate.build_journals(
        paths,
        first=DAY,
        last=DAY,
        author="Example",
        timezone_name=TZ,
        output=tmp_path / "journal",
        select="default",
        max_input_bytes=budget,
        **runner_config(tmp_path),
    )[0]

    record, _ = generate._read_revision(Path(result["revision"]))
    assert record["generation_options"]["model_input"]["selection"]["omitted"]["evt_thread"] == (
        "over_budget"
    )


def test_credential_like_text_is_dropped_from_any_source(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = read_jsonl(paths.normalized_event_path(DAY))
    rows[1].update(text="Door code: api_key=sk-live-0123456789abcdefghijKLMN")
    write_jsonl(paths.normalized_event_path(DAY), rows)
    directory = journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)

    selected, omitted = default_selection(directory, max_bytes=1024 * 1024)

    assert omitted == {rows[1]["event_id"]: "credential_like"}
    assert selected == [rows[0]["event_id"]]


def test_screen_covers_nested_metadata_but_ignores_fields_that_stay_local(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = read_jsonl(paths.normalized_event_path(DAY))
    rows[0]["raw_fragment"] = {"headers": {"Subject": "Password: synthetic-password"}}
    rows[1]["source_urls"] = ["https://example.test/?api_key=private-value"]
    rows.append(_email("evt_subject", 9, []) | {"conversation_label": "api_key=synthetic-value"})
    rows.append(_email("evt_pin", 10, []) | {"raw_fragment": {"passcode": 123456}})
    write_jsonl(paths.normalized_event_path(DAY), rows)
    directory = journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)
    selected, omitted = default_selection(directory, max_bytes=10**6)
    assert selected == ["evt_break"]
    assert omitted == dict.fromkeys(("evt_mail", "evt_subject", "evt_pin"), "credential_like")


def test_budget_ranks_events_by_their_encoded_size_in_the_request(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = [
        _email("larger", 9, [], "🦫" * 100),
        _email("smaller", 10, [], "x" * 200) | {"source_urls": ["x" * 2000]},
    ]
    write_jsonl(paths.normalized_event_path(DAY), rows)
    directory = journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)
    _, summary = journal.model_input(directory, event_ids=["smaller"])
    selected, omitted = default_selection(directory, max_bytes=summary["bytes"])
    assert selected == ["smaller"]
    assert omitted == {"larger": "over_budget"}


def test_busy_day_finds_the_exact_budget_cut_in_few_measurements(tmp_path):
    paths = workspace(tmp_path / "inputs")
    rows = [_email(f"e{i:03}", 9, [], text="x" * (10 + i)) for i in range(160)]
    write_jsonl(paths.normalized_event_path(DAY), rows)
    directory = journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)
    wanted = [row["event_id"] for row in rows[:30]]
    _, summary = journal.model_input(directory, event_ids=wanted)
    calls = 0

    def measure(content):
        nonlocal calls
        calls += 1
        return len(content.encode())

    selected, omitted = default_selection(directory, max_bytes=summary["bytes"], measure=measure)
    assert selected == wanted
    assert len(omitted) == 130
    assert calls <= 10


def _photo(number, *, source="immich", **fragment):
    asset = f"00000000-0000-4000-8000-{number:012d}"
    return {
        "event_id": f"evt_{source.replace('-', '_')}_{number:03d}",
        "date": DAY,
        "source": source,
        "kind": "photo",
        "timestamp": f"2026-03-30T{8 + number // 60:02d}:{number % 60:02d}:00-06:00",
        "text": "Photo taken in Calgary, Alberta, Canada. Shows: a frozen lake.",
        "source_urls": [f"https://photos.example.test/photos/{asset}"],
        "raw_ref": None,
        "raw_fragment": fragment,
        "tags": ["photo", source],
    }


def _photo_packet(tmp_path, photos):
    paths = workspace(tmp_path / "inputs")
    rows = read_jsonl(paths.normalized_event_path(DAY)) + photos
    write_jsonl(paths.normalized_event_path(DAY), rows)
    directory = journal.prepare_journal(paths, day=DAY, author="Example", timezone_name=TZ)
    return paths, directory


def test_a_busy_photo_day_is_sampled_and_keeps_favorites_and_messages(tmp_path):
    photos = [_photo(n, **({"favorite": True} if n in (3, 4) else {})) for n in range(200)]
    _, directory = _photo_packet(tmp_path, photos)
    selected, omitted = default_selection(directory, max_bytes=1024 * 1024)
    kept = [int(event[-3:]) for event in selected if event.startswith("evt_immich")]
    assert len(kept) == 40 and {3, 4} <= set(kept)
    # Spread over the day, not the first forty.
    assert kept[-1] > 180 and max(b - a for a, b in zip(kept, kept[1:], strict=False)) < 12
    assert set(omitted.values()) == {"photo_sample"}
    assert {"evt_break", "evt_mail"} <= set(selected)


def test_photos_make_room_before_messages_do(tmp_path):
    # Larger than any photo, so size alone would drop it first.
    chat = _photo(0, source="telegram") | {"event_id": "evt_chat", "kind": "message"}
    chat["text"] = "A long message. " * 200
    _, directory = _photo_packet(tmp_path, [chat, *(_photo(n) for n in range(1, 6))])
    _, full = journal.model_input(directory, max_bytes=1024 * 1024)
    selected, omitted = default_selection(directory, max_bytes=full["bytes"] - 900)
    assert "evt_chat" in selected
    assert any(event.startswith("evt_immich") for event in omitted)


def test_an_entry_links_the_photo_itself_only_for_a_plain_library_page(tmp_path):
    good, bad = _photo(1), _photo(2)
    bad["source_urls"] = ["https://photos.example.test/photos/x][elisp:(error)"]
    paths, directory = _photo_packet(tmp_path, [good, bad])
    body = f"I walked by a lake.[fn:{good['event_id']}] Later too.[fn:{bad['event_id']}]"
    entry = journal.save_journal(paths, packet_dir=directory, body=body, model="test").read_text()
    assert f"[[{good['source_urls'][0]}][photo 08:01]]" in entry
    assert "elisp" not in entry and "[photo 08:02]]" in entry
