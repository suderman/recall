"""Conversations waiting on the author: someone else spoke last and the author has not answered.

Chat sources come from Recall's normalized days, using the tags in
`recall.normalize.reply_tags`. Email is asked of notmuch at run time, since its
`replied` tag is live and Recall's email copy is only nightly.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Any

from recall.connectors.email.notmuch import run_notmuch_command
from recall.normalize.reply_tags import (
    ACKNOWLEDGED,
    AUTOMATED,
    DIRECT,
    FROM_ME,
    GROUP,
    MENTION,
    REACTION,
)
from recall.storage.jsonl import normalized_events_path
from recall.storage.paths import RecallPaths
from recall.storage.references import raw_reference

CHAT_SOURCES = ("slack", "telegram", "bluebubbles", "gmessages")
SOURCES = (*CHAT_SOURCES, "email")
SOURCE_NAMES = {
    "slack": "Slack",
    "telegram": "Telegram",
    "bluebubbles": "iMessage",
    "gmessages": "Google Messages",
    "email": "Email",
}
TEXT_SHOWN = 200
CONTEXT_TEXT = 500
CONTEXT_MESSAGES = 5
# Context may reach back before the window, to show what the author last said.
CONTEXT_DAYS = 3


@dataclass(frozen=True, slots=True)
class WaitingItem:
    source: str
    conversation: str
    direct: bool
    # Why it counts: "direct", "mention" (named or replied to in a group) or "thread".
    reason: str
    sender: str
    timestamp: str
    text: str
    unanswered: int
    # When the oldest unanswered message arrived.
    first_unanswered: str = ""
    evidence: str | None = None
    original: str | None = None
    message_id: str | None = None
    # The conversation's last messages, the author's included, oldest first, so a
    # reader can judge whether the last word needs an answer.
    context: list[dict[str, Any]] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class _Located:
    event: dict[str, Any]
    path: Path
    line: int


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _load_events(roots: Iterable[RecallPaths], first: date, last: date) -> list[_Located]:
    """Recent chat events; a later root wins an identical event ID, as in the search index."""
    found: dict[str, _Located] = {}
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    for paths in roots:
        for day in days:
            path = normalized_events_path(paths.normalized, day.isoformat())
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    event = json.loads(line)
                    tags = event.get("tags") or []
                    if (
                        event.get("kind") == "message"
                        and event.get("source") in CHAT_SOURCES
                        and (DIRECT in tags or GROUP in tags)
                    ):
                        found[event["event_id"]] = _Located(event, path, number)
    return list(found.values())


def _unit(event: dict[str, Any]) -> tuple[str, str, str, str]:
    # A Slack channel thread is its own conversation; elsewhere a reply stays in the chat.
    tags = event.get("tags") or []
    thread = event.get("thread_id") or "" if event["source"] == "slack" and GROUP in tags else ""
    return (event["source"], event.get("account") or "", event.get("conversation_id") or "", thread)


class _Names:
    """Display names for identities: a bound person, else an alias, else the raw value."""

    def __init__(self, paths: RecallPaths | None) -> None:
        self._names: dict[str, str] = {}
        database = paths.database if paths else None
        if database is None or not database.is_file():
            return
        uri = f"file:{database}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            tables = {row[0] for row in connection.execute("select name from sqlite_master")}
            if not {"identities", "persons"} <= tables:
                return
            aliases: dict[str, list[str]] = defaultdict(list)
            if "identity_aliases" in tables:
                for identity_id, alias in connection.execute(
                    "select identity_id, value from identity_aliases order by created_at"
                ):
                    aliases[identity_id].append(alias)
            for identity_id, name, value in connection.execute(
                "select i.identity_id, p.display_name, i.value from identities i"
                " left join persons p on p.person_id = i.person_id"
            ):
                # A full name reads better than a handle, and either beats an opaque ID.
                spoken = sorted(aliases[identity_id], key=lambda alias: " " not in alias)
                self._names[identity_id] = name or next(iter(spoken), value)

    def __call__(self, identity: str | None, fallback: str = "unknown sender") -> str:
        return self._names.get(identity or "", identity or fallback)


SLACK_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def _readable(event: dict[str, Any], names: _Names, limit: int = TEXT_SHOWN) -> str:
    text = str(event.get("text") or "")
    if event["source"] == "slack":
        text = SLACK_MENTION.sub(
            lambda m: "@" + names(f"ident_slack_{m.group(1)}", m.group(1)), text
        )
    return " ".join(text.split())[:limit]


def _label(event: dict[str, Any], sender: str, direct: bool) -> str:
    label = str(event.get("conversation_label") or "")
    opaque = not label or label == event.get("conversation_id") or ";" in label
    return sender if direct and opaque else label or str(event.get("conversation_id") or "")


def _context_entry(event: dict[str, Any], names: _Names, tags: set[str]) -> dict[str, Any]:
    from_me = FROM_ME in tags
    return {
        "sender": "me" if from_me else names(event.get("sender_identity_id"), "unknown sender"),
        "from_me": from_me,
        "timestamp": event["timestamp"],
        "text": " ".join(_readable(event, names, limit=CONTEXT_TEXT).split()),
        "reaction": REACTION in tags,
    }


def chat_waiting(
    roots: Iterable[RecallPaths],
    *,
    people: RecallPaths | None,
    since: datetime,
    until: datetime | None = None,
    sources: Iterable[str] = CHAT_SOURCES,
    context: int = CONTEXT_MESSAGES,
) -> list[WaitingItem]:
    until = until or datetime.now(timezone.utc)
    wanted = set(sources)
    # Day files are local dates; read a day past each end and filter on the instant.
    located = [
        item
        for item in _load_events(
            roots, since.date() - timedelta(days=CONTEXT_DAYS), until.date() + timedelta(days=1)
        )
        if item.event["source"] in wanted
    ]
    units: dict[tuple[str, str, str, str], list[_Located]] = defaultdict(list)
    for item in located:
        units[_unit(item.event)].append(item)

    names = _Names(people)
    items: list[WaitingItem] = []
    for unit, members in units.items():
        members.sort(key=lambda item: _instant(item.event["timestamp"]))
        tags_of = [set(item.event.get("tags") or []) for item in members]
        # Writing, a tapback, or reacting to a message all count as answering.
        answered = max(
            (
                index
                for index, tags in enumerate(tags_of)
                if FROM_ME in tags or ACKNOWLEDGED in tags
            ),
            default=-1,
        )
        # Whoever has written as the author here is the author, as in a note to self,
        # whose received copy arrives untagged beside the sent one.
        mine = {
            item.event.get("sender_identity_id")
            for item, tags in zip(members, tags_of, strict=True)
            if FROM_ME in tags
        } - {None}
        pending = [
            item
            for item, tags in zip(members[answered + 1 :], tags_of[answered + 1 :], strict=True)
            if not tags & {FROM_ME, REACTION, AUTOMATED}
            and item.event.get("sender_identity_id") not in mine
            and since <= _instant(item.event["timestamp"]) <= until
        ]
        if not pending:
            continue
        direct = DIRECT in tags_of[-1]
        if direct:
            reason = "direct"
        elif any(MENTION in (item.event.get("tags") or []) for item in pending):
            reason = "mention"
        elif unit[3] and answered >= 0:
            reason = "thread"
        else:
            continue
        latest = pending[-1]
        event = latest.event
        original, _ = raw_reference(event, latest.path)
        sender = names(event.get("sender_identity_id"), event.get("conversation_label") or "")
        items.append(
            WaitingItem(
                source=event["source"],
                conversation=_label(event, sender, direct),
                direct=direct,
                reason=reason,
                sender=sender,
                timestamp=event["timestamp"],
                text=_readable(event, names),
                unanswered=len(pending),
                first_unanswered=pending[0].event["timestamp"],
                evidence=f"{latest.path}:{latest.line}",
                original=str(original) if original else None,
                context=[
                    _context_entry(item.event, names, tags)
                    for item, tags in list(zip(members, tags_of, strict=True))[-context:]
                ]
                if context
                else [],
            )
        )
    return items


NotmuchRunner = Callable[[list[str]], str]


def _own_addresses(runner: NotmuchRunner) -> set[str]:
    addresses: set[str] = set()
    for key in ("user.primary_email", "user.other_email"):
        try:
            value = runner(["notmuch", "config", "get", key])
        except RuntimeError:
            continue
        addresses.update(part.strip().lower() for part in re.split(r"[;\n]", value) if part.strip())
    return addresses


def _flatten(node: Any) -> Iterable[dict[str, Any]]:
    # notmuch show nests threads as [message, [replies...]] pairs.
    if isinstance(node, dict):
        yield node
    elif isinstance(node, list):
        for child in node:
            yield from _flatten(child)


BULK_PRECEDENCE = {"bulk", "list", "junk"}


def _email_time(message: dict[str, Any]) -> str:
    stamp = datetime.fromtimestamp(int(message.get("timestamp") or 0), tz=timezone.utc)
    return stamp.isoformat().replace("+00:00", "Z")


def _bulk(message: dict[str, Any]) -> bool:
    """Newsletters and machine mail mark themselves in headers notmuch does not return."""
    filenames = message.get("filename") or []
    for filename in filenames if isinstance(filenames, list) else [filenames]:
        try:
            with open(filename, "rb") as stream:
                parsed = BytesHeaderParser().parse(stream)
        except OSError:
            continue
        auto = str(parsed.get("Auto-Submitted") or "no").strip().lower()
        precedence = str(parsed.get("Precedence") or "").strip().lower()
        return (
            bool(parsed.get("List-Unsubscribe") or parsed.get("List-Id") or auto != "no")
            or precedence in BULK_PRECEDENCE
        )
    return False


# Where a reply's own text ends and the quoted thread begins.
QUOTE_START = re.compile(
    r"^(On .+wrote:|-{2,} ?Original Message ?-{2,}|_{10,}|From: .+|--\s?)$", re.IGNORECASE
)


def _plain_parts(part: Any) -> Iterable[str]:
    if isinstance(part, list):
        for child in part:
            yield from _plain_parts(child)
    elif isinstance(part, dict):
        content = part.get("content")
        if part.get("content-type") == "text/plain" and isinstance(content, str):
            yield content
        elif isinstance(content, list):
            yield from _plain_parts(content)


def _email_text(runner: NotmuchRunner, message_id: str) -> str:
    """The new text of one message: plain parts, without the quoted thread below it."""
    shown = json.loads(
        runner(
            [
                "notmuch",
                "show",
                "--format=json",
                "--body=true",
                "--entire-thread=false",
                f"id:{message_id}",
            ]
        )
        or "[]"
    )
    message = next(
        (item for item in _flatten(shown) if "body" in item and item.get("id") == message_id),
        None,
    )
    lines: list[str] = []
    for text in _plain_parts(message.get("body") if message else []):
        raw = text.splitlines()
        for index, line in enumerate(raw):
            # Mail clients wrap a long "On ..., Name <address> wrote:" over two lines.
            joined = f"{line.strip()} {raw[index + 1].strip()}" if index + 1 < len(raw) else ""
            if QUOTE_START.match(line.strip()) or (
                line.startswith("On ") and joined.endswith("wrote:")
            ):
                break
            if not line.startswith(">"):
                lines.append(line)
    return " ".join(" ".join(lines).split())[:CONTEXT_TEXT]


def email_waiting(
    *,
    since: datetime,
    runner: NotmuchRunner = run_notmuch_command,
    context: int = CONTEXT_MESSAGES,
) -> list[WaitingItem]:
    """Inbox mail sent to the author, from someone the author has written to, still unanswered."""
    mine = _own_addresses(runner)
    if not mine:
        return []
    to_me = " or ".join(f"to:{address}" for address in sorted(mine))
    query = (
        f"tag:inbox and date:@{int(since.timestamp())}.. and not tag:deleted and not tag:spam"
        f" and ({to_me})"
    )
    threads = json.loads(
        runner(["notmuch", "show", "--format=json", "--body=false", "--entire-thread=true", query])
        or "[]"
    )
    written_to: dict[str, bool] = {}
    from_me = " or ".join(f"from:{address}" for address in sorted(mine))

    def corresponded(address: str) -> bool:
        if address not in written_to:
            count = runner(["notmuch", "count", f"({from_me}) and to:{address}"])
            written_to[address] = int(count.strip() or 0) > 0
        return written_to[address]

    items: list[WaitingItem] = []
    for thread in threads:
        messages = sorted(
            (message for message in _flatten(thread) if "headers" in message),
            key=lambda message: int(message.get("timestamp") or 0),
        )

        def sender(message: dict[str, Any]) -> tuple[str, str]:
            name, address = parseaddr(str(message["headers"].get("From") or ""))
            return name, address.lower()

        answered = max(
            (index for index, message in enumerate(messages) if sender(message)[1] in mine),
            default=-1,
        )
        pending = [
            message
            for message in messages[answered + 1 :]
            if message.get("match")
            and "replied" not in (message.get("tags") or [])
            and int(message.get("timestamp") or 0) >= since.timestamp()
        ]
        if not pending:
            continue
        latest = pending[-1]
        name, address = sender(latest)
        if not address or not corresponded(address) or _bulk(latest):
            continue
        headers = latest["headers"]
        recipients = {
            addr.lower()
            for _, addr in getaddresses(
                [str(headers.get("To") or ""), str(headers.get("Cc") or "")]
            )
        }
        items.append(
            WaitingItem(
                source="email",
                conversation=str(headers.get("Subject") or "(no subject)"),
                direct=len(recipients - mine) == 0,
                reason="direct",
                sender=name or address,
                timestamp=_email_time(latest),
                text="",
                unanswered=len(pending),
                first_unanswered=_email_time(pending[0]),
                message_id=str(latest.get("id") or "") or None,
                context=[
                    {
                        "sender": "me"
                        if sender(message)[1] in mine
                        else sender(message)[0] or sender(message)[1],
                        "from_me": sender(message)[1] in mine,
                        "timestamp": _email_time(message),
                        "text": _email_text(runner, str(message["id"])),
                        "reaction": False,
                    }
                    for message in messages[-context:]
                ]
                if context
                else [],
            )
        )
    return items


def waiting(
    roots: Iterable[RecallPaths],
    *,
    people: RecallPaths | None,
    since: datetime,
    sources: Iterable[str] = SOURCES,
    email_runner: NotmuchRunner = run_notmuch_command,
    context: int = CONTEXT_MESSAGES,
) -> list[WaitingItem]:
    wanted = set(sources)
    items = chat_waiting(
        roots, people=people, since=since, sources=wanted & set(CHAT_SOURCES), context=context
    )
    if "email" in wanted:
        items.extend(email_waiting(since=since, runner=email_runner, context=context))
    return sorted(items, key=lambda item: _instant(item.timestamp), reverse=True)


def render_waiting(items: list[WaitingItem], *, since: datetime) -> str:
    local_since = since.astimezone().strftime("%Y-%m-%d %H:%M")
    if not items:
        return f"Nothing is waiting on you since {local_since}.\n"
    plural = "" if len(items) == 1 else "s"
    lines = [f"Waiting on you: {len(items)} conversation{plural} since {local_since}", ""]
    for item in items:
        when = _instant(item.timestamp).astimezone().strftime("%a %b %-d %H:%M")
        kind = (
            "direct" if item.direct else ("mentioned" if item.reason == "mention" else item.reason)
        )
        count = f", {item.unanswered} unanswered" if item.unanswered > 1 else ""
        lines.append(f"{SOURCE_NAMES[item.source]} · {item.conversation} ({kind}) · {when}{count}")
        lines.append(f"  {item.sender}: {item.text}" if item.text else f"  From {item.sender}")
        if item.message_id:
            lines.append(f"  Email: notmuch show id:{item.message_id}")
        if item.evidence:
            lines.append(f"  Evidence: {item.evidence}")
        if item.original:
            lines.append(f"  Original evidence: {item.original}")
        lines.append("")
    return "\n".join(lines)
