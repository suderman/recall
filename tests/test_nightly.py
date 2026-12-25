import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SCRIPT = Path(__file__).parents[1] / "examples/nightly.sh"


def _nightly(
    tmp_path, *days, failed_stage="", failed_day="", existing=(), sources=("slack",), slots=None
):
    home = tmp_path / "recall"
    config = home / "archive/config/sources"
    config.mkdir(parents=True)
    for source in sources:
        (config / f"{source}.toml").write_text("")
    journal = tmp_path / "journal"
    for day in existing:
        entry = journal / day[:4] / day[5:7] / f"{day}.org"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("")
    commands = tmp_path / "commands"
    binary = tmp_path / "bin"
    binary.mkdir()
    stub = binary / "recall"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$* pi=${PI_CODING_AGENT_DIR##*/}" >> "$COMMAND_LOG"\n'
        'if [[ $1 == "$FAILED_STAGE" ]]; then exit 2; fi\n'
        'if [[ $1 == journal && " $* " == *" --from $FAILED_DAY "* ]]; then exit 3; fi\n'
        "if [[ $1 == journal && $PI_CODING_AGENT_DIR == */exhausted ]]; then exit 4; fi\n"
    )
    stub.chmod(0o700)
    env = {"PI_CODING_AGENT_DIR": str(tmp_path / "pi")}
    if slots is not None:
        # June stub: print the next slot from the list on each pick.
        (tmp_path / "slots").write_text("".join(f"{slot}\n" for slot in slots))
        june = binary / "june"
        june.write_text('#!/usr/bin/env bash\nhead -1 "$SLOTS"; sed -i 1d "$SLOTS"\n')
        june.chmod(0o700)
        env = {"SLOTS": str(tmp_path / "slots")}
    result = subprocess.run(
        ["bash", str(SCRIPT), *days],
        env={
            **{k: v for k, v in os.environ.items() if k != "PI_CODING_AGENT_DIR"},
            "PATH": f"{binary}:{os.environ['PATH']}",
            "RECALL_HOME": str(home),
            "RECALL_AUTHOR": "Jon Suderman",
            "RECALL_JOURNAL_OUTPUT": str(journal),
            **env,
            "COMMAND_LOG": str(commands),
            "FAILED_STAGE": failed_stage,
            "FAILED_DAY": failed_day or "none",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    lines = commands.read_text().splitlines() if commands.exists() else []
    return result, lines, (home / "nightly.log").read_text()


def _journal_days(lines):
    return [line.split("--from ")[1].split()[0] for line in lines if line.startswith("journal")]


@pytest.mark.parametrize(
    ("failed_stage", "expected_status", "expected_last_command"),
    [("", 0, "journal"), ("capture", 1, "journal"), ("rebuild", 2, "rebuild")],
)
def test_nightly_reports_capture_failure_after_publication(
    tmp_path, failed_stage, expected_status, expected_last_command
):
    result, lines, log = _nightly(tmp_path, "2026-10-12", failed_stage=failed_stage)
    assert result.returncode == expected_status, result.stderr
    assert lines[-1].split()[0] == expected_last_command
    assert ("Slack capture failed" in result.stderr) == (failed_stage == "capture")
    assert f"exit={expected_status} days=2026-10-12" in log


def test_nightly_catches_up_only_missing_recent_days(tmp_path):
    today = datetime.now(ZoneInfo("America/Edmonton")).date()
    recent = [(today - timedelta(days=i)).isoformat() for i in range(7, 0, -1)]
    result, lines, _ = _nightly(tmp_path, existing=recent[2:5])
    assert result.returncode == 0, result.stderr
    assert _journal_days(lines) == recent[:2] + recent[5:]
    rebuild = next(line for line in lines if line.startswith("rebuild"))
    assert f"--from {recent[0]} --to {today.isoformat()}" in rebuild


def test_nightly_with_nothing_missing_still_refreshes_search(tmp_path):
    today = datetime.now(ZoneInfo("America/Edmonton")).date()
    recent = [(today - timedelta(days=i)).isoformat() for i in range(7, 0, -1)]
    result, lines, log = _nightly(tmp_path, existing=recent)
    assert result.returncode == 0, result.stderr
    assert _journal_days(lines) == []
    assert any(line.startswith("search index") for line in lines)
    assert "days=-" in log


def test_one_failed_day_does_not_block_the_rest(tmp_path):
    result, lines, _ = _nightly(tmp_path, "2026-10-11", "2026-10-12", failed_day="2026-10-11")
    assert result.returncode == 1
    assert _journal_days(lines) == ["2026-10-11", "2026-10-12"]
    assert "journal for 2026-10-11 failed" in result.stderr


def test_out_of_order_days_replay_from_the_earliest_request(tmp_path):
    result, lines, _ = _nightly(tmp_path, "2026-10-12", "2026-10-09")
    assert result.returncode == 0, result.stderr
    assert "--from 2026-10-09 " in next(line for line in lines if line.startswith("rebuild"))
    assert _journal_days(lines) == ["2026-10-12", "2026-10-09"]


def test_search_index_failure_still_writes_journals(tmp_path):
    result, lines, _ = _nightly(tmp_path, "2026-10-12", failed_stage="search")
    assert result.returncode == 1
    assert _journal_days(lines) == ["2026-10-12"]
    assert "search index failed" in result.stderr


@pytest.mark.parametrize("sources", [("slack",), ("slack", "telegram")])
def test_telegram_replays_and_feeds_journals_only_when_configured(tmp_path, sources):
    result, lines, _ = _nightly(tmp_path, "2026-10-12", sources=sources)
    assert result.returncode == 0, result.stderr
    journal = next(line for line in lines if line.startswith("journal"))
    telegram = "telegram" in sources
    assert ("replays/telegram" in journal) == telegram
    assert any("--source telegram" in line for line in lines) == telegram


def test_google_messages_join_when_gmcli_has_an_archive(tmp_path):
    store = tmp_path / "recall/gmessages"
    store.mkdir(parents=True)
    (store / "gmcli.db").write_text("")
    raw = tmp_path / "recall/archive/data/raw/gmessages"
    raw.mkdir(parents=True)
    result, lines, _ = _nightly(tmp_path, "2026-10-12")
    assert result.returncode == 0, result.stderr
    assert any(line.startswith("capture gmessages") for line in lines)
    assert any("--source gmessages" in line for line in lines)
    journal = next(line for line in lines if line.startswith("journal"))
    assert "replays/gmessages" in journal


def test_journal_days_repick_and_retry_when_a_login_is_exhausted(tmp_path):
    # Day one: picked login is exhausted, retry picks a fresh one. Day two: the same
    # login is picked twice, so it fails without a pointless retry.
    slots = ["exhausted", "pi1", "exhausted", "exhausted"]
    result, lines, _ = _nightly(tmp_path, "2026-10-11", "2026-10-12", slots=slots)
    journals = [
        (line.split("--from ")[1].split()[0], line.split("pi=")[1])
        for line in lines
        if line.startswith("journal")
    ]
    assert journals == [
        ("2026-10-11", "exhausted"),
        ("2026-10-11", "pi1"),
        ("2026-10-12", "exhausted"),
    ]
    assert result.returncode == 1
    assert "retrying on another Pi login" in result.stderr


def _photo_setup(tmp_path, env):
    archive = tmp_path / "recall/archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / ".env").write_text(env)
    (tmp_path / "recall/replays/bluebubbles/data").mkdir(parents=True)
    # The stub does not replay; the real command creates this.
    (tmp_path / "recall/replays/photos/data/normalized").mkdir(parents=True)


def test_photos_look_back_a_week_and_feed_the_journal(tmp_path):
    _photo_setup(tmp_path, "IMMICH_API_KEY=x\nRECALL_VISION_URL=http://vision.test\n")
    result, lines, log = _nightly(tmp_path, "2026-10-12")
    assert result.returncode == 0, result.stderr
    today = datetime.now(ZoneInfo("America/Edmonton")).date()
    window = f"--from {today - timedelta(days=7)} --to {today}"
    photos = [line for line in lines if "immich" in line or "message-photo" in line]
    assert [line.split()[:2] for line in photos] == [
        ["capture", "immich"],
        ["capture", "message-photos"],
        ["rebuild", "--root"],
    ]
    assert all(window in line for line in photos)
    assert "--source immich --source message-photo" in photos[2]
    assert "replays/photos" in next(line for line in lines if line.startswith("journal"))
    assert "photos=ok" in log


def test_photo_failure_is_logged_but_never_fails_the_night(tmp_path):
    _photo_setup(tmp_path, "IMMICH_API_KEY=x\nRECALL_VISION_URL=http://vision.test\n")
    result, lines, log = _nightly(tmp_path, "2026-10-12", failed_stage="capture", sources=())
    assert result.returncode == 0, result.stderr
    assert "Immich capture failed" in result.stderr
    assert _journal_days(lines) == ["2026-10-12"]
    assert "exit=0" in log and "photos=failed" in log


def test_photos_stay_off_until_configured(tmp_path):
    archive = tmp_path / "recall/archive"
    archive.mkdir(parents=True)
    (archive / ".env").write_text("IMMICH_API_KEY=\n")
    result, lines, log = _nightly(tmp_path, "2026-10-12")
    assert result.returncode == 0, result.stderr
    assert not any(word in line for line in lines for word in ("immich", "message-photo"))
    assert not any("replays/photos" in line for line in lines)
    assert "photos=off" in log


def test_contacts_sync_runs_when_an_address_book_exists(tmp_path, monkeypatch):
    book = tmp_path / "contacts"
    book.mkdir()
    monkeypatch.setenv("RECALL_CONTACTS_DIR", str(book))
    result, lines, _ = _nightly(tmp_path, "2026-10-12")
    assert result.returncode == 0, result.stderr
    sync = [line for line in lines if line.startswith("entities sync contacts")]
    assert sync and f"--dir {book}" in sync[0]
    assert lines.index(sync[0]) < next(
        i for i, line in enumerate(lines) if line.startswith("rebuild")
    )
