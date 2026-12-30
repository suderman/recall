from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "refresh.sh"


def _refresh(tmp_path, *, hold_lock=False, failing="", vision=False):
    home = tmp_path / "recall"
    (home / "archive/config/sources").mkdir(parents=True)
    (home / "archive/config/sources/slack.toml").write_text("")
    (home / "archive/config/sources/telegram.toml").write_text("")
    (home / "gmessages").mkdir()
    (home / "gmessages/gmcli.db").write_text("")
    (home / "bluebubbles/data").mkdir(parents=True)
    if vision:
        (home / "archive/.env").write_text("RECALL_VISION_URL=http://desktop:11434\n")
        for name in ("bluebubbles", "telegram"):
            (home / "replays" / name / "data").mkdir(parents=True)
    binary = tmp_path / "bin"
    binary.mkdir()
    stub = binary / "recall"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$COMMAND_LOG"\n'
        '[[ -n $FAILING && " $* " == *" $FAILING "* ]] && exit 2\n'
        "exit 0\n"
    )
    stub.chmod(0o700)
    log = tmp_path / "commands"
    lock = None
    if hold_lock:
        lock = (home / "update.lock").open("w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env={
                **os.environ,
                "PATH": f"{binary}:{os.environ['PATH']}",
                "RECALL_HOME": str(home),
                "COMMAND_LOG": str(log),
                "FAILING": failing,
            },
            text=True,
            capture_output=True,
            check=False,
        )
    finally:
        if lock:
            lock.close()
    return result, log.read_text().splitlines() if log.exists() else []


def test_refresh_captures_and_replays_two_days_of_chat(tmp_path):
    result, lines = _refresh(tmp_path)
    assert result.returncode == 0, result.stderr
    assert [line.split()[:2] for line in lines] == [
        ["capture", "slack"],
        ["rebuild", "--root"],
        ["capture", "gmessages"],
        ["rebuild", "--root"],
        ["rebuild", "--root"],
        ["rebuild", "--root"],
    ]
    rebuilds = [line for line in lines if line.startswith("rebuild")]
    assert [line.split("--source ")[1] for line in rebuilds] == [
        "slack",
        "gmessages",
        "telegram",
        "bluebubbles",
    ]
    assert all("--from" in line and "--to" in line for line in rebuilds)
    assert "/replays/local " in rebuilds[0]


def test_refresh_skips_while_another_update_holds_the_lock(tmp_path):
    result, lines = _refresh(tmp_path, hold_lock=True)
    assert result.returncode == 0
    assert lines == []
    assert "already running" in result.stderr


def test_refresh_keeps_going_after_a_failure_and_reports_it(tmp_path):
    result, lines = _refresh(tmp_path, failing="slack")
    assert result.returncode == 1
    assert "Slack capture failed" in result.stderr
    assert any("--source bluebubbles" in line for line in lines)


def test_refresh_describes_new_message_photos_and_forgives_a_failure(tmp_path):
    result, lines = _refresh(tmp_path, vision=True)
    assert result.returncode == 0, result.stderr
    assert "capture message-photos" in lines[-2] and "--telegram" in lines[-2]
    assert "/replays/photos " in lines[-1] and lines[-1].endswith("--source message-photo")
    (tmp_path / "again").mkdir()
    result, _ = _refresh(tmp_path / "again", vision=True, failing="message-photos")
    assert result.returncode == 0 and "message photo capture failed" in result.stderr
