import json

import pytest
from test_journals import DAY, TZ, workspace
from typer.testing import CliRunner

from recall.cli.main import app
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


def test_input_view_cli_reports_rule_and_reasons_without_prose(tmp_path):
    directory = packet(tmp_path)

    result = CliRunner().invoke(
        app, ["journal", "input-view", "--packet", str(directory), "--select", "default"]
    )

    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["selection"] == {
        "rule": RULE,
        "omitted": {
            "evt_blank": "email:empty_body",
            "evt_news": "email:bulk",
            "evt_receipt": "email:automated",
            "evt_secret": "credential_like",
        },
    }
    assert summary["events"] == 5
    assert "Long history" not in result.output


def test_input_view_refuses_both_explicit_events_and_a_rule(tmp_path):
    directory = packet(tmp_path)

    result = CliRunner().invoke(
        app,
        [
            "journal",
            "input-view",
            "--packet",
            str(directory),
            "--select",
            "default",
            "--event",
            "evt_mail",
        ],
    )

    assert result.exit_code != 0
    assert "either" in result.output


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


def test_build_refuses_both_a_view_and_a_rule(tmp_path):
    from test_journals import runner_config

    from recall.synthesize import generate

    packet(tmp_path)
    paths = journal.RecallPaths.from_root(tmp_path / "inputs")
    with pytest.raises(ValueError, match="either"):
        generate.build_journals(
            paths,
            first=DAY,
            last=DAY,
            author="Example",
            timezone_name=TZ,
            output=tmp_path / "journal",
            select="default",
            input_view=tmp_path / "view.json",
            **runner_config(tmp_path),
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
