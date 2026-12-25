from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from recall.connectors.telegram.normalize import _reply_tags as telegram_reply_tags
from recall.normalize.reply_tags import automated_number, reply_tags
from recall.storage.jsonl import normalized_events_path
from recall.storage.paths import RecallPaths
from recall.waiting import chat_waiting, email_waiting, render_waiting, waiting

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=7)


def _event(n, source, conversation, minutes, *, tags, sender="ident_x", thread=None, text="hi"):
    stamp = (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    return {
        "event_id": f"evt_{n}",
        "source": source,
        "account": "personal",
        "timestamp": stamp,
        "date": stamp[:10],
        "kind": "message",
        "conversation_id": conversation,
        "conversation_label": f"Chat {conversation}",
        "thread_id": thread,
        "sender_identity_id": None if "from_me" in tags else sender,
        "text": text,
        "raw_ref": None,
        "tags": ["message", *tags],
    }


def _root(tmp_path, events):
    paths = RecallPaths.from_root(tmp_path / "replay")
    path = normalized_events_path(paths.normalized, NOW.date().isoformat())
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    return paths


def _waiting(tmp_path, events):
    items = chat_waiting([_root(tmp_path, events)], people=None, since=SINCE, until=NOW)
    return {(item.source, item.conversation): item for item in items}


def test_direct_chat_waits_until_answered_or_acknowledged(tmp_path):
    items = _waiting(
        tmp_path,
        [
            # Answered: Jon wrote after them.
            _event(1, "telegram", "a", 30, tags=["direct"]),
            _event(2, "telegram", "a", 20, tags=["from_me", "direct"]),
            # Waiting: two messages since Jon last wrote.
            _event(3, "bluebubbles", "b", 50, tags=["from_me", "direct"]),
            _event(4, "bluebubbles", "b", 40, tags=["direct"]),
            _event(5, "bluebubbles", "b", 35, tags=["direct"], text="dinner?"),
            # Jon's tapback answers; it is a from_me reaction event.
            _event(6, "bluebubbles", "c", 40, tags=["direct"]),
            _event(7, "bluebubbles", "c", 39, tags=["from_me", "direct", "reaction"]),
            # Jon reacted to their last message.
            _event(8, "slack", "d", 40, tags=["direct"]),
            _event(9, "slack", "d", 39, tags=["direct", "acknowledged"]),
            # A verification code is not a conversation.
            _event(10, "gmessages", "e", 10, tags=["direct", "automated"]),
        ],
    )
    assert list(items) == [("bluebubbles", "Chat b")]
    assert items["bluebubbles", "Chat b"].unanswered == 2
    assert items["bluebubbles", "Chat b"].text == "dinner?"


def test_future_reply_cannot_hide_pending_messages_or_enter_context(tmp_path):
    events = [
        _event(1, "telegram", "a", 15, tags=["direct"], text="Ready?"),
        _event(2, "telegram", "a", -10, tags=["direct", "from_me"]),
    ]
    paths = _root(tmp_path, events)
    [item] = chat_waiting([paths], people=None, since=SINCE, until=NOW)
    assert [row["text"] for row in item.context] == ["Ready?"]


def test_waiting_keeps_physical_line_numbers_and_hides_broken_links(tmp_path):
    event = _event(1, "telegram", "a", 10, tags=["direct"])
    event["raw_ref"] = {"path": "data/raw/missing.jsonl"}
    paths = _root(tmp_path, [event])
    path = paths.normalized_event_path(event["date"])
    path.write_text("\n" + path.read_text())
    [item] = chat_waiting([paths], people=None, since=SINCE, until=NOW)
    assert item.evidence == f"{path}:2"
    assert item.original is None


def test_email_only_skips_chat_files_and_reports_broken_notmuch(tmp_path):
    from recall.connectors.email.notmuch import NotmuchCommandError

    paths = _root(tmp_path, [])
    paths.normalized_event_path(NOW.date().isoformat()).write_text("unreadable")

    def unavailable(_):
        raise NotmuchCommandError("notmuch unavailable")

    with pytest.raises(NotmuchCommandError, match="unavailable"):
        waiting([paths], people=None, since=SINCE, sources=["email"], email_runner=unavailable)


def test_groups_wait_only_when_jon_is_addressed(tmp_path):
    items = _waiting(
        tmp_path,
        [
            _event(1, "telegram", "chatter", 30, tags=["group"]),
            _event(2, "telegram", "asked", 30, tags=["group", "mention"]),
            _event(3, "telegram", "asked", 31, tags=["group"]),
            # A Slack thread Jon posted in, then someone replied.
            _event(4, "slack", "C1", 60, tags=["group"], thread="100.0"),
            _event(5, "slack", "C1", 50, tags=["from_me", "group"], thread="100.0"),
            _event(6, "slack", "C1", 40, tags=["group"], thread="100.0"),
            # Another thread in the same channel that Jon never joined.
            _event(7, "slack", "C1", 40, tags=["group"], thread="200.0"),
        ],
    )
    assert {key: item.reason for key, item in items.items()} == {
        ("telegram", "Chat asked"): "mention",
        ("slack", "Chat C1"): "thread",
    }


def test_old_messages_and_untagged_replays_are_ignored(tmp_path):
    items = _waiting(
        tmp_path,
        [
            _event(1, "telegram", "old", 60 * 24 * 8, tags=["direct"]),
            {**_event(2, "telegram", "untagged", 10, tags=[]), "tags": ["message"]},
        ],
    )
    assert items == {}


def test_opaque_direct_labels_use_the_sender(tmp_path):
    event = _event(1, "bluebubbles", "iMessage;-;+14035550101", 10, tags=["direct"])
    event["conversation_label"] = "iMessage;-;+14035550101"
    items = chat_waiting([_root(tmp_path, [event])], people=None, since=SINCE, until=NOW)
    assert items[0].conversation == "ident_x"


@pytest.mark.parametrize(
    ("handle", "automated"),
    [
        ("956652", True),
        ("+18447190408", True),
        ("(855) 999-4395", True),
        ("+14035550101", False),
        ("someone@example.com", False),
        ("", False),
    ],
)
def test_automated_numbers(handle, automated):
    assert automated_number(handle) is automated


def test_reply_tags_never_mark_jon_as_mentioning_himself():
    assert reply_tags(from_me=True, direct=False, mention=True, automated=True) == [
        "from_me",
        "group",
    ]


def test_a_note_to_self_is_not_waiting(tmp_path):
    sent = _event(1, "bluebubbles", "self", 30, tags=["from_me", "direct"], text="buy milk")
    # iMessage delivers a note to self twice: sent, and received from Jon's own handle.
    received = _event(2, "bluebubbles", "self", 30, tags=["direct"], text="buy milk")
    sent["sender_identity_id"] = received["sender_identity_id"] = "ident_me"
    items = _waiting(
        tmp_path,
        [sent, received, _event(3, "bluebubbles", "sam", 20, tags=["direct"], sender="ident_me")],
    )
    # Only within its own conversation: elsewhere the same identity is not known to be Jon.
    assert list(items) == [("bluebubbles", "Chat sam")]


def test_telegram_service_notices_are_automated():
    private = {"chat": {"type": {"@type": "chatTypePrivate"}}}
    view = ("1", set(), set())
    notice = {"chat_id": 777000, "is_outgoing": False, "sender_id": {"user_id": 777000}}
    assert telegram_reply_tags(private, notice, {}, view) == ["direct", "automated"]
    person = {**notice, "sender_id": {"user_id": 5}}
    assert telegram_reply_tags(private, person, {}, view) == ["direct"]


def test_telegram_reply_to_an_outgoing_message_is_a_mention():
    payload = {"chat": {"type": {"@type": "chatTypeBasicGroup"}}}
    message = {
        "chat_id": 7,
        "is_outgoing": False,
        "sender_id": {"user_id": 5},
        "reply_to": {"@type": "messageReplyToMessage", "chat_id": 7, "message_id": 70},
    }
    view = ("1", {("7", "70")}, {"@jon"})
    assert telegram_reply_tags(payload, message, {}, view) == ["group", "mention"]
    named = {
        "text": {
            "text": "hey @Jon",
            "entities": [{"offset": 4, "length": 4, "type": {"@type": "textEntityTypeMention"}}],
        }
    }
    assert telegram_reply_tags(payload, {**message, "reply_to": None}, named, view) == [
        "group",
        "mention",
    ]


def test_email_waits_for_people_jon_has_written_to(tmp_path):
    newsletter = tmp_path / "newsletter.eml"
    newsletter.write_bytes(b"From: News <news@shop.example>\nList-Unsubscribe: <mailto:x>\n\nhi\n")
    personal = tmp_path / "personal.eml"
    personal.write_bytes(b"From: Ariel <ariel@example.com>\n\nhi\n")
    stamp = int((NOW - timedelta(hours=1)).timestamp())

    def message(identifier, sender, filename, *, tags=("inbox",), offset=0):
        return {
            "id": identifier,
            "match": True,
            "timestamp": stamp + offset,
            "tags": list(tags),
            "filename": [str(filename)],
            "headers": {"From": sender, "To": "jon@example.com", "Subject": identifier},
        }

    threads = [
        [[message("waiting", "Ariel <ariel@example.com>", personal), []]],
        [
            [
                message(
                    "replied", "Ariel <ariel@example.com>", personal, tags=("inbox", "replied")
                ),
                [],
            ]
        ],
        [
            [
                message("answered", "Ariel <ariel@example.com>", personal),
                [[message("mine", "Jon <jon@example.com>", personal, offset=5), []]],
            ]
        ],
        [[message("stranger", "Bob <bob@example.com>", personal), []]],
        [[message("bulk", "News <news@shop.example>", newsletter), []]],
    ]

    def runner(arguments):
        if arguments[:3] == ["notmuch", "config", "get"]:
            return "jon@example.com\n" if arguments[3] == "user.primary_email" else ""
        if arguments[1] == "show":
            return json.dumps(threads)
        if arguments[1] == "count":
            return "0\n" if "bob@example.com" in arguments[2] else "3\n"
        raise AssertionError(arguments)

    items = email_waiting(since=SINCE, runner=runner)
    assert [item.message_id for item in items] == ["waiting"]
    assert "From Ariel" in render_waiting(items, since=SINCE)


def test_context_shows_the_exchange_including_jon(tmp_path):
    events = [
        _event(1, "telegram", "a", 50, tags=["direct"], text="Can you call the dentist?"),
        _event(2, "telegram", "a", 40, tags=["from_me", "direct"], text="Done, booked Friday"),
        _event(3, "telegram", "a", 30, tags=["direct"], text="Thanks!"),
    ]
    paths = _root(tmp_path, events)
    [item] = chat_waiting([paths], people=None, since=SINCE, until=NOW, context=2)
    assert item.first_unanswered == events[2]["timestamp"]
    assert [(entry["sender"], entry["text"]) for entry in item.context] == [
        ("me", "Done, booked Friday"),
        ("ident_x", "Thanks!"),
    ]
    [bare] = chat_waiting([paths], people=None, since=SINCE, until=NOW, context=0)
    assert bare.context == []


def test_email_context_keeps_new_text_and_drops_the_quote():
    from recall.waiting import _email_text

    shown = [
        [
            [
                {
                    "id": "m1",
                    "body": [
                        {
                            "content-type": "multipart/alternative",
                            "content": [
                                {
                                    "content-type": "text/plain",
                                    "content": (
                                        "Sounds good, see you Friday.\n\n"
                                        "On Tue, Jon wrote:\n> Lunch Friday?\n"
                                    ),
                                },
                                {"content-type": "text/html", "content": "<p>ignored</p>"},
                            ],
                        }
                    ],
                },
                [],
            ]
        ]
    ]
    assert _email_text(lambda arguments: json.dumps(shown), "m1") == (
        "Sounds good, see you Friday."
    )


@pytest.mark.parametrize(
    "quote",
    [
        "On Tue, Dec 8, 2026 at 3:22 PM Angie Lang <\nangie@example.com> wrote:\n> earlier",
        "________________________________\nFrom: Angie Lang\nSent: Tuesday",
        "-----Original Message-----\nFrom: Angie",
    ],
)
def test_email_text_stops_at_each_quote_style(quote):
    from recall.waiting import _email_text

    message = {
        "id": "m2",
        "body": [{"content-type": "text/plain", "content": f"Works for me.\n\n{quote}\n"}],
    }
    # notmuch would also return other thread messages; only the asked-for one is read.
    other = {"id": "m1", "body": [{"content-type": "text/plain", "content": "First message"}]}
    shown = [[[other, [[message, []]]]]]
    assert _email_text(lambda arguments: json.dumps(shown), "m2") == "Works for me."
