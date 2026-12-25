"""Incremental Slack capture of replies to threads started before the cursor."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from recall.connectors.slack.api import SlackApiClient
from recall.connectors.slack.capture import (
    SLACK_CURSOR_KEY,
    capture_slack_incremental,
    iso_datetime_to_slack_ts,
    local_day_bounds,
)
from recall.connectors.slack.normalize import normalize_slack_day
from recall.storage.jsonl import normalized_events_path
from recall.storage.paths import RecallPaths
from recall.storage.state import get_connector_cursor, set_connector_cursor
from recall.waiting import chat_waiting

# Mountain time without tzdata: December is UTC-7.
MOUNTAIN = timezone(timedelta(hours=-7))


@pytest.fixture(autouse=True)
def _mountain_time(monkeypatch):
    monkeypatch.setenv("TZ", "MST7MDT,M3.2.0,M11.1.0")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("day,hours", [("2025-03-09", 23), ("2025-11-02", 25)])
def test_daily_window_uses_local_offsets_at_both_ends(day, hours):
    first, last = local_day_bounds(day)
    assert Decimal(last) - Decimal(first) == hours * 3600 - Decimal("0.000001")


def test_incremental_boundaries_keep_slack_microseconds():
    assert iso_datetime_to_slack_ts("2026-03-31T12:00:00.999999Z") == "1774958400.999999"


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=MOUNTAIN)


def ts(moment: datetime, micro: int = 100) -> str:
    return f"{int(moment.timestamp())}.{micro:06d}"


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# Thursday: Jon asks in a channel. Friday 17:06: the last message before the weekend.
THU_PARENT = ts(at(10, 10))
FRI_LAST = ts(at(11, 17, 6))
# Saturday: the first reply to Jon's Thursday message, which had no thread until then.
SAT_REPLY = ts(at(12, 11))
# Monday morning: an unrelated DM, and a first reply to Friday's message.
MON_DM = ts(at(14, 8, 30))
MON_REPLY = ts(at(14, 8, 45))


class ScriptedSlack:
    """A workspace whose messages appear at their own timestamps.

    History and replies show only what exists at ``now``. Thread parents carry
    ``reply_count`` and ``latest_reply`` as Slack computes them then, so a message
    gains them when its first reply arrives.
    """

    def __init__(self) -> None:
        self.now = Decimal(0)
        self.top: dict[str, list[dict]] = {"C123": [], "D456": []}
        self.replies: dict[tuple[str, str], list[dict]] = {}
        self.calls: list[tuple] = []
        self.report_latest_reply = True

    def post(self, channel: str, stamp: str, user: str, text: str, *, parent: str | None = None):
        if parent is None:
            self.top[channel].append({"ts": stamp, "user": user, "text": text})
        else:
            self.replies.setdefault((channel, parent), []).append(
                {"ts": stamp, "thread_ts": parent, "user": user, "text": text}
            )

    def visible(self, rows: list[dict]) -> list[dict]:
        return [dict(row) for row in rows if Decimal(row["ts"]) <= self.now]

    def auth_test(self) -> dict:
        return {"team": "Example", "team_id": "T1", "user": "jon", "user_id": "USELF"}

    def list_users(self) -> list[dict]:
        return [
            {"id": "USELF", "name": "jon", "profile": {"display_name": "Jon"}},
            {"id": "UPEER", "name": "ariel", "profile": {"display_name": "Ariel"}},
        ]

    def list_conversations(self, *, include_archived: bool = True) -> list[dict]:
        return [
            {"id": "C123", "name": "webteam", "is_archived": False},
            {"id": "D456", "is_im": True, "user": "UPEER", "is_archived": False},
        ]

    def fetch_history(self, channel_id, *, oldest, latest, inclusive=True):
        self.calls.append(("history", channel_id, oldest, latest, inclusive))
        lower, upper = Decimal(oldest), Decimal(latest)
        rows = []
        for message in self.visible(self.top[channel_id]):
            stamp = Decimal(message["ts"])
            if (stamp > lower or (inclusive and stamp == lower)) and stamp <= upper:
                replies = self.visible(self.replies.get((channel_id, message["ts"]), []))
                if replies:
                    message.update(
                        thread_ts=message["ts"],
                        reply_count=len(replies),
                        latest_reply=max((reply["ts"] for reply in replies), key=Decimal),
                    )
                    if not self.report_latest_reply:
                        del message["latest_reply"]
                rows.append(message)
        return rows

    def fetch_replies(self, channel_id, *, ts):
        self.calls.append(("replies", channel_id, ts))
        parent = next(row for row in self.top[channel_id] if row["ts"] == ts)
        return [dict(parent, thread_ts=ts)] + self.visible(self.replies[(channel_id, ts)])

    def run(self, paths: RecallPaths, moment: datetime, **kwargs):
        """One scheduled capture at ``moment``, from the stored cursor."""
        self.now = Decimal(moment.timestamp())
        cursor = get_connector_cursor(
            paths, source="slack", account="work", cursor_key=SLACK_CURSOR_KEY
        )
        return capture_slack_incremental(
            paths,
            client=self,
            account="work",
            cursor_before=cursor,
            since=None if cursor else iso(at(10, 0)),
            until=iso(moment),
            **kwargs,
        )


def raw_rows(paths: RecallPaths, day: str) -> list[dict]:
    path = paths.raw_capture_dir("slack", day) / "messages.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def stored(paths: RecallPaths) -> dict[str, tuple[str, str | None]]:
    rows = {}
    for day in ("2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14"):
        for row in raw_rows(paths, day):
            key = row["message"]["ts"]
            assert key not in rows, f"duplicate raw row for {key}"
            rows[key] = (day, row.get("parent_ts"))
    return rows


def weekend(slack: ScriptedSlack, paths: RecallPaths, *, weekend_runs: bool) -> None:
    slack.post("C123", THU_PARENT, "USELF", "Can someone check the invoice export?")
    slack.post("C123", FRI_LAST, "UPEER", "Heading out, see you Monday")
    first = slack.run(paths, at(11, 18))
    assert first.cursor_after == FRI_LAST

    slack.post("C123", SAT_REPLY, "UPEER", "Checked it, totals match", parent=THU_PARENT)
    if weekend_runs:
        # Quiet weekend: every run finds no new top-level message.
        slack.run(paths, at(12, 12))
        slack.run(paths, at(13, 12))

    slack.post("D456", MON_DM, "UPEER", "Morning")
    slack.post("C123", MON_REPLY, "USELF", "Thanks, have a good one", parent=FRI_LAST)
    slack.run(paths, at(14, 9))


@pytest.mark.parametrize("weekend_runs", [True, False], ids=["quiet-weekend", "cursor-jumps"])
def test_replies_to_threads_older_than_the_cursor_are_captured(tmp_path, weekend_runs) -> None:
    paths = RecallPaths.from_root(tmp_path)
    slack = ScriptedSlack()

    weekend(slack, paths, weekend_runs=weekend_runs)
    # Later runs change nothing.
    slack.run(paths, at(14, 9, 15))
    slack.run(paths, at(14, 9, 30))

    assert stored(paths) == {
        THU_PARENT: ("2026-12-10", None),
        FRI_LAST: ("2026-12-11", None),
        SAT_REPLY: ("2026-12-12", THU_PARENT),
        MON_DM: ("2026-12-14", None),
        MON_REPLY: ("2026-12-14", FRI_LAST),
    }
    cursor = get_connector_cursor(
        paths, source="slack", account="work", cursor_key=SLACK_CURSOR_KEY
    )
    assert cursor is not None and cursor.cursor_value == MON_REPLY


def test_recovered_replies_reach_history_and_waiting_with_their_thread(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    weekend(ScriptedSlack(), paths, weekend_runs=False)
    for day in ("2026-12-10", "2026-12-11", "2026-12-12", "2026-12-14"):
        normalize_slack_day(paths, date=day)

    saturday = [
        json.loads(line)
        for line in normalized_events_path(paths.normalized, "2026-12-12").read_text().splitlines()
    ]
    assert [(e["date"], e["thread_id"], e["conversation_id"]) for e in saturday] == [
        ("2026-12-12", THU_PARENT, "C123")
    ]
    assert saturday[0]["timestamp"] == "2026-12-12T18:00:00.000100Z"

    items = chat_waiting([paths], people=None, since=at(12, 0), until=at(14, 10))
    items = [item for item in items if not item.direct]  # Monday's DM waits too
    assert [(item.reason, item.timestamp, item.unanswered) for item in items] == [
        ("thread", "2026-12-12T18:00:00.000100Z", 1)
    ]
    assert [entry["text"] for entry in items[0].context] == [
        "Can someone check the invoice export?",
        "Checked it, totals match",
    ]


def test_only_threads_with_replies_after_the_cursor_are_fetched(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    slack = ScriptedSlack()
    old = ts(datetime(2026, 11, 25, 9, tzinfo=MOUNTAIN))  # beyond 14 days before the cursor
    answered = ts(at(9, 9))
    slack.post("C123", old, "USELF", "Old question")
    slack.post("C123", answered, "USELF", "Answered question")
    slack.post("C123", ts(at(9, 10)), "UPEER", "Answer", parent=answered)
    slack.post("C123", FRI_LAST, "UPEER", "Heading out")
    slack.now = Decimal(at(11, 18).timestamp())
    capture_slack_incremental(
        paths,
        client=slack,
        account="work",
        cursor_before=None,
        since=iso(datetime(2026, 11, 20, tzinfo=MOUNTAIN)),
        until=iso(at(11, 18)),
    )
    # A reply to the thread from beyond the lookback, and one after the run's end.
    slack.post("C123", ts(at(12, 11)), "UPEER", "Late answer", parent=old)
    slack.post("C123", ts(at(13, 12, 5)), "UPEER", "Second answer", parent=answered)
    slack.calls.clear()

    sunday = at(13, 12)
    slack.now = Decimal(at(13, 12, 10).timestamp())  # the reply lands while the run is going
    cursor = get_connector_cursor(
        paths, source="slack", account="work", cursor_key=SLACK_CURSOR_KEY
    )
    result = capture_slack_incremental(
        paths,
        client=slack,
        account="work",
        cursor_before=cursor,
        since=None,
        until=iso(sunday),
    )

    history = [call for call in slack.calls if call[0] == "history"]
    assert {call[2] for call in history} == {f"{Decimal(FRI_LAST) - 14 * 86400:.6f}"}
    assert all(call[4] is True for call in history)
    # The thread is fetched because Slack says it has a newer reply, but the reply
    # is past this run's end, so it is left for the next run and the cursor holds.
    assert [call for call in slack.calls if call[0] == "replies"] == [("replies", "C123", answered)]
    assert result.stored_messages == 0
    assert result.threads_rechecked == 1
    assert result.cursor_after == FRI_LAST and result.cursor_updated is False

    slack.calls.clear()
    nxt = slack.run(paths, at(13, 12, 15))
    assert nxt.stored_messages == 1 and nxt.cursor_after == ts(at(13, 12, 5))
    assert stored(paths)[ts(at(13, 12, 5))] == ("2026-12-13", answered)
    assert ts(at(12, 11)) not in stored(paths)  # coverage limit: parent beyond the lookback

    slack.calls.clear()
    idle = slack.run(paths, at(13, 12, 30))
    assert idle.stored_messages == 0 and idle.threads_rechecked == 0
    assert [call for call in slack.calls if call[0] == "replies"] == []


def test_rerun_from_the_same_cursor_does_not_duplicate_recovered_replies(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    slack = ScriptedSlack()
    slack.post("C123", THU_PARENT, "USELF", "Can someone check the invoice export?")
    slack.post("C123", FRI_LAST, "UPEER", "Heading out")
    slack.run(paths, at(11, 18))
    cursor = get_connector_cursor(
        paths, source="slack", account="work", cursor_key=SLACK_CURSOR_KEY
    )
    slack.post("C123", SAT_REPLY, "UPEER", "Checked it", parent=THU_PARENT)
    slack.now = Decimal(at(12, 12).timestamp())

    # A run that wrote its rows but died before saving the cursor, then the retry.
    for _ in range(2):
        capture_slack_incremental(
            paths,
            client=slack,
            account="work",
            cursor_before=cursor,
            since=None,
            until=iso(at(12, 12)),
        )
    assert [row["message"]["ts"] for row in raw_rows(paths, "2026-12-12")] == [SAT_REPLY]


def test_lookback_reads_history_through_the_paging_and_rate_limited_api(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    cursor_value = FRI_LAST
    requests: list[tuple[str, dict]] = []
    sleeps: list[float] = []
    throttled: set[str] = set()

    def handle(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = dict(request.url.params)
        requests.append((method, params))
        if method not in throttled and method in {"conversations.history", "conversations.replies"}:
            throttled.add(method)
            return httpx.Response(429, headers={"Retry-After": "3"})
        if method == "auth.test":
            return httpx.Response(200, json={"ok": True, "user_id": "USELF", "team_id": "T1"})
        if method == "users.list":
            return httpx.Response(200, json={"ok": True, "members": []})
        if method == "users.conversations":
            return httpx.Response(200, json={"ok": True, "channels": [{"id": "C123", "name": "w"}]})
        if method == "conversations.history":
            if not params.get("cursor"):
                # Newest first, as Slack pages; the second page holds Jon's Thursday parent.
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "messages": [{"ts": FRI_LAST, "user": "UPEER", "text": "Heading out"}],
                        "has_more": True,
                        "response_metadata": {"next_cursor": "page2"},
                    },
                )
            parent = {
                "ts": THU_PARENT,
                "thread_ts": THU_PARENT,
                "user": "USELF",
                "text": "Can someone check the invoice export?",
                "reply_count": 2,
                "latest_reply": SAT_REPLY,
            }
            return httpx.Response(200, json={"ok": True, "messages": [parent]})
        if method == "conversations.replies":
            first = [{"ts": THU_PARENT, "thread_ts": THU_PARENT, "user": "USELF"}]
            first.append({"ts": ts(at(10, 11)), "thread_ts": THU_PARENT, "user": "UPEER"})
            if not params.get("cursor"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "messages": first,
                        "has_more": True,
                        "response_metadata": {"next_cursor": "r2"},
                    },
                )
            reply = {"ts": SAT_REPLY, "thread_ts": THU_PARENT, "user": "UPEER", "text": "ok"}
            return httpx.Response(200, json={"ok": True, "messages": [reply]})
        raise AssertionError(method)

    cursor = set_connector_cursor(
        paths,
        source="slack",
        account="work",
        cursor_key=SLACK_CURSOR_KEY,
        cursor_value=cursor_value,
    )
    with httpx.Client(
        base_url="https://slack.com/api/", transport=httpx.MockTransport(handle)
    ) as http:
        api = SlackApiClient("fixture", client=http, sleep_fn=sleeps.append)
        result = capture_slack_incremental(
            paths,
            client=api,
            account="work",
            cursor_before=cursor,
            since=None,
            until=iso(at(14, 9)),
        )

    history = [params for method, params in requests if method == "conversations.history"]
    assert len(history) == 3 and sleeps == [3, 3]
    assert history[-1]["cursor"] == "page2"
    assert history[0]["oldest"] == f"{Decimal(FRI_LAST) - 14 * 86400:.6f}"
    assert history[0]["inclusive"] == "true"
    replies = [params for method, params in requests if method == "conversations.replies"]
    assert [params.get("cursor") for params in replies] == [None, None, "r2"]
    assert {params["ts"] for params in replies} == {THU_PARENT}
    # Only the reply after the cursor is new; the Thursday reply was already captured.
    assert result.stored_messages == 1 and result.cursor_after == SAT_REPLY
    assert [row["message"]["ts"] for row in raw_rows(paths, "2026-12-12")] == [SAT_REPLY]
    assert raw_rows(paths, "2026-12-10") == []


def test_older_thread_without_latest_reply_is_checked(tmp_path) -> None:
    paths = RecallPaths.from_root(tmp_path)
    slack = ScriptedSlack()
    slack.report_latest_reply = False
    slack.post("C123", THU_PARENT, "USELF", "Can someone check the invoice export?")
    slack.post("C123", ts(at(10, 11)), "UPEER", "Looking", parent=THU_PARENT)
    slack.post("C123", FRI_LAST, "UPEER", "Heading out")
    slack.run(paths, at(11, 18))
    slack.post("C123", SAT_REPLY, "UPEER", "Checked it", parent=THU_PARENT)

    result = slack.run(paths, at(12, 12))

    assert result.threads_rechecked == 1
    assert stored(paths)[SAT_REPLY] == ("2026-12-12", THU_PARENT)
    assert [row["message"]["ts"] for row in raw_rows(paths, "2026-12-10")] == [
        THU_PARENT,
        ts(at(10, 11)),
    ]
