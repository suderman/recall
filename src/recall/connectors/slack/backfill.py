from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

from recall.connectors.slack.capture import (
    SlackCaptureClient,
    build_user_lookup,
    build_user_profiles,
    collect_slack_window,
    conversation_kind,
    conversation_label,
    merge_message_rows,
    parse_date,
    should_expand_thread,
    ts_sort_key,
    write_day_capture,
)
from recall.normalize.time import day_bounds
from recall.storage.jsonl import read_jsonl, write_jsonl, write_text_atomic
from recall.storage.paths import RecallPaths

FORMAT = "recall-slack-backfill-v1"
CONVERSATION_PLAN_FORMAT = "recall-slack-conversation-backfill-v1"
FILES = ("metadata.json", "conversations.json", "messages.jsonl")
LIMITS = [
    "Only conversations visible to the configured user token are queried.",
    "Replies to parents outside the requested daily history window may be missing.",
    "Slack retention, deleted messages, and inaccessible conversations are not recoverable.",
]


def _checksums(directory: Path) -> dict[str, str]:
    return {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in FILES}


def _saved(directory: Path, options: dict[str, Any]) -> dict[str, Any] | None:
    if not directory.exists():
        return None
    proof = directory / "backfill.json"
    if not proof.is_file():
        raise ValueError(f"Refusing to replace an existing Slack capture: {directory}")
    try:
        row = json.loads(proof.read_text())
    except (ValueError, OSError) as exc:
        raise ValueError(f"Unreadable Slack capture checkpoint: {proof}") from exc
    if not isinstance(row, dict) or row.get("status") not in {"captured", "queried-empty"}:
        raise ValueError(f"Invalid Slack capture checkpoint: {proof}")
    if row.get("format") != FORMAT or row.get("options") != options:
        raise ValueError(f"Existing capture has different backfill options: {directory}")
    if _checksums(directory) != row.get("checksums"):
        raise ValueError(f"Saved Slack capture changed: {directory}")
    return row


def _day_for_slack_ts(ts: str, timezone_name: str) -> str:
    whole, _, _ = str(ts).partition(".")
    return (
        datetime.fromtimestamp(int(whole), tz=timezone.utc)
        .astimezone(ZoneInfo(timezone_name))
        .date()
        .isoformat()
    )


def _conversation_row(
    conversation: dict[str, Any],
    user_lookup: dict[str, str],
    *,
    top_level_message_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": conversation["id"],
        "label": conversation_label(conversation, user_lookup),
        "kind": conversation_kind(conversation),
        "name": conversation.get("name"),
        "is_archived": bool(conversation.get("is_archived")),
        "is_im": bool(conversation.get("is_im")),
        "is_mpim": bool(conversation.get("is_mpim")),
        "is_private": bool(conversation.get("is_private")),
        "other_user_id": conversation.get("user"),
        "purpose": conversation.get("purpose", {}).get("value"),
        "top_level_message_count": top_level_message_count,
    }


def _prepare_backfill_workspace(
    paths: RecallPaths,
    output: RecallPaths,
    *,
    first: str,
    last: str,
    account: str,
    timezone_name: str,
    include_archived: bool,
) -> tuple[list[str], dict[str, Any], Path, Path]:
    if paths.root.is_relative_to(output.root) or output.root.is_relative_to(paths.root):
        raise ValueError("Backfill output must be separate from and not overlap the source root")
    start, stop = parse_date(first), parse_date(last)
    if start > stop or not account.strip():
        raise ValueError("Provide an account and an ordered inclusive date range")
    days = [(start + timedelta(days=n)).isoformat() for n in range((stop - start).days + 1)]
    day_bounds(first, timezone_name)  # Validate timezone before creating output.
    options = {"account": account, "timezone": timezone_name, "include_archived": include_archived}
    state = output.state / "backfill" / "slack.jsonl"
    lock_path = state.parent / "slack.lock"
    destinations = [output.raw / "slack", state, lock_path]
    destinations.extend(output.raw_capture_dir("slack", day) for day in days)
    protected = [
        part.resolve()
        for part in (paths.raw, paths.normalized, paths.artifacts, paths.state, paths.entities)
    ]
    for destination in destinations:
        resolved = destination.resolve()
        if not resolved.is_relative_to(output.root) or any(
            resolved.is_relative_to(part) for part in protected
        ):
            raise ValueError("Backfill paths must stay inside a separate output workspace")
    state.parent.mkdir(parents=True, exist_ok=True)
    return days, options, state, lock_path


def _load_existing_state(
    output: RecallPaths,
    state: Path,
    days: list[str],
    options: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any] | None], set[tuple[Any, Any]]]:
    jobs = {row["date"]: row for row in read_jsonl(state)} if state.exists() else {}
    if any(row.get("format") != FORMAT or row.get("options") != options for row in jobs.values()):
        raise ValueError("Unrecognized or incompatible Slack backfill checkpoint file")
    # Published bundles also bind the workspace if the range checkpoint was lost.
    owned = {}
    for proof in (output.raw / "slack").glob("*/backfill.json"):
        if not proof.parent.resolve().is_relative_to(output.root):
            raise ValueError("Saved backfill must stay inside the output workspace")
        owned[proof.parent.name] = _saved(proof.parent, options)
    cached = {
        day: owned.get(day) or _saved(output.raw_capture_dir("slack", day), options) for day in days
    }
    workspaces = {
        tuple(row["workspace"])
        for row in [*jobs.values(), *owned.values()]
        if row and row.get("workspace")
    }
    if len(workspaces) > 1:
        raise ValueError("Output workspace contains conflicting Slack account identities")
    return jobs, cached, workspaces


def _publish_day_bundle(
    output: RecallPaths,
    *,
    day: str,
    account: str,
    options: dict[str, Any],
    oldest: str,
    latest: str,
    auth: dict[str, Any],
    users: dict[str, str],
    user_profiles: dict[str, dict[str, Any]],
    conversations: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    collection_stats: dict[str, int],
    workspace: tuple[Any, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {"format": FORMAT, "date": day, "options": options, "reused": False}
    directory = output.raw_capture_dir("slack", day)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".slack-backfill-", dir=directory.parent) as name:
        staging = RecallPaths.from_root(Path(name))
        result = write_day_capture(
            staging,
            date=day,
            account=account,
            auth=auth,
            users=users,
            user_profiles=user_profiles,
            conversations=conversations,
            messages=messages,
        )
        metadata = json.loads(result.metadata_path.read_text())
        metadata["backfill_window"] = {
            "oldest": oldest,
            "latest": latest,
            **options,
        }
        metadata["coverage_limits"] = LIMITS
        metadata["collection_stats"] = collection_stats
        write_text_atomic(result.metadata_path, json.dumps(metadata, sort_keys=True) + "\n")
        row.update(
            status="captured" if messages else "queried-empty",
            stored_messages=len(messages),
            collection_stats=collection_stats,
            workspace=list(workspace),
            coverage_limits=LIMITS,
            checksums=_checksums(result.raw_dir),
        )
        write_text_atomic(result.raw_dir / "backfill.json", json.dumps(row, sort_keys=True) + "\n")
        for file in (*FILES, "backfill.json"):
            with (result.raw_dir / file).open("rb") as handle:
                os.fsync(handle.fileno())
        os.rename(result.raw_dir, directory)
    return row


def backfill_slack(
    paths: RecallPaths,
    output: RecallPaths,
    *,
    client: SlackCaptureClient,
    first: str,
    last: str,
    account: str,
    timezone_name: str,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """Capture immutable daily bundles in a separate workspace, never live cursors."""
    days, options, state, lock_path = _prepare_backfill_workspace(
        paths,
        output,
        first=first,
        last=last,
        account=account,
        timezone_name=timezone_name,
        include_archived=include_archived,
    )
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another Slack backfill is running in this output workspace") from exc
        jobs, cached, workspaces = _load_existing_state(output, state, days, options)
        results = []
        for day in days:
            saved = cached[day]
            row: dict[str, Any]
            if saved is not None:
                row = {**saved, "reused": True}
            else:
                lower, upper = day_bounds(day, timezone_name)
                oldest = f"{lower.timestamp():.6f}"
                latest = f"{Decimal(str(upper.timestamp())) - Decimal('0.000001'):.6f}"
                row = {"format": FORMAT, "date": day, "options": options, "reused": False}
                try:
                    capture = collect_slack_window(
                        client,
                        account=account,
                        oldest=oldest,
                        latest=latest,
                        include_archived=include_archived,
                    )
                    workspace = (capture.auth.get("team_id"), capture.auth.get("user_id"))
                    if not all(workspace) or (workspaces and workspace not in workspaces):
                        raise ValueError("Slack token workspace/user differs from saved backfill")
                    workspaces.add(workspace)
                    messages = merge_message_rows(
                        [],
                        [
                            item
                            for item in capture.messages
                            if Decimal(oldest) <= Decimal(item["message"]["ts"]) <= Decimal(latest)
                        ],
                    )
                    ids = {item["conversation_id"] for item in messages}
                    conversations = [item for item in capture.conversations if item["id"] in ids]
                    row = _publish_day_bundle(
                        output,
                        day=day,
                        account=account,
                        options=options,
                        oldest=oldest,
                        latest=latest,
                        auth=capture.auth,
                        users=capture.users,
                        user_profiles=capture.user_profiles,
                        conversations=conversations,
                        messages=messages,
                        collection_stats=capture.stats,
                        workspace=workspace,
                    )
                except Exception as exc:
                    row.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            jobs[day] = row
            write_jsonl(state, [jobs[key] for key in sorted(jobs)])
            results.append(row)
            if row["status"] == "failed":
                break
        return results


def _fetch_history_page(
    client: SlackCaptureClient,
    channel_id: str,
    *,
    oldest: str,
    latest: str,
    cursor: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    page_fn = getattr(client, "fetch_history_page", None)
    if callable(page_fn):
        return page_fn(
            channel_id,
            oldest=oldest,
            latest=latest,
            inclusive=True,
            cursor=cursor,
        )
    if cursor is not None:
        return [], None
    return client.fetch_history(channel_id, oldest=oldest, latest=latest, inclusive=True), None


def backfill_slack_by_conversation(
    paths: RecallPaths,
    output: RecallPaths,
    *,
    client: SlackCaptureClient,
    first: str,
    last: str,
    account: str,
    timezone_name: str,
    include_archived: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Page each conversation once over the full range, then publish immutable daily bundles."""
    days, options, state, lock_path = _prepare_backfill_workspace(
        paths,
        output,
        first=first,
        last=last,
        account=account,
        timezone_name=timezone_name,
        include_archived=include_archived,
    )
    state_dir = output.state / "backfill" / "slack-conversations"
    if not state_dir.resolve().is_relative_to(output.root):
        raise ValueError("Backfill paths must stay inside a separate output workspace")

    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another Slack backfill is running in this output workspace") from exc
        jobs, cached, workspaces = _load_existing_state(output, state, days, options)
        if all(cached[day] is not None for day in days):
            results = []
            for day in days:
                saved = cached[day]
                assert saved is not None
                row = {**saved, "reused": True}
                jobs[day] = row
                results.append(row)
            write_jsonl(state, [jobs[key] for key in sorted(jobs)])
            return results

        lower_start, _ = day_bounds(first, timezone_name)
        _, upper_end = day_bounds(last, timezone_name)
        range_oldest = f"{lower_start.timestamp():.6f}"
        range_latest = f"{Decimal(str(upper_end.timestamp())) - Decimal('0.000001'):.6f}"

        plan_path = state_dir / "plan.json"
        progress_path = state_dir / "progress.json"
        channels_dir = state_dir / "channels"
        by_day_dir = state_dir / "by-day"

        auth = client.auth_test()
        workspace = (auth.get("team_id"), auth.get("user_id"))
        if not all(workspace) or (workspaces and workspace not in workspaces):
            raise ValueError("Slack token workspace/user differs from saved backfill")
        workspaces.add(workspace)

        if plan_path.exists():
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            if (
                plan.get("format") != CONVERSATION_PLAN_FORMAT
                or plan.get("options") != options
                or plan.get("first") != first
                or plan.get("last") != last
                or tuple(plan.get("workspace") or ()) != workspace
            ):
                raise ValueError("Incompatible in-progress Slack conversation backfill plan")
            progress: dict[str, dict[str, Any]] = (
                json.loads(progress_path.read_text(encoding="utf-8"))
                if progress_path.exists()
                else {}
            )
        else:
            users_raw = client.list_users()
            user_lookup = build_user_lookup(users_raw)
            user_profiles = build_user_profiles(users_raw)
            conversations_raw = client.list_conversations(include_archived=True)
            plan = {
                "format": CONVERSATION_PLAN_FORMAT,
                "options": options,
                "first": first,
                "last": last,
                "range_oldest": range_oldest,
                "range_latest": range_latest,
                "workspace": list(workspace),
                "auth": auth,
                "users": user_lookup,
                "user_profiles": user_profiles,
                "conversations": conversations_raw,
            }
            state_dir.mkdir(parents=True, exist_ok=True)
            channels_dir.mkdir(parents=True, exist_ok=True)
            write_text_atomic(plan_path, json.dumps(plan, sort_keys=True) + "\n")
            progress = {}
            write_text_atomic(progress_path, json.dumps(progress, sort_keys=True) + "\n")

        user_lookup = plan["users"]
        user_profiles = plan["user_profiles"]
        conversations_raw = plan["conversations"]
        total_listed = len(conversations_raw)
        skipped_archived = sum(
            1 for conv in conversations_raw if conv.get("is_archived") and not include_archived
        )
        selected_conversations = [
            conv for conv in conversations_raw if include_archived or not conv.get("is_archived")
        ]
        checked = len(selected_conversations)
        conversation_meta = {
            conv["id"]: _conversation_row(conv, user_lookup) for conv in selected_conversations
        }

        def save_progress() -> None:
            write_text_atomic(progress_path, json.dumps(progress, sort_keys=True) + "\n")

        for index, conv in enumerate(selected_conversations, start=1):
            cid = str(conv["id"])
            meta = conversation_meta[cid]
            entry = progress.setdefault(
                cid,
                {
                    "status": "in_progress",
                    "cursor": None,
                    "history_done": False,
                    "threads_done": [],
                    "pages": 0,
                    "messages_written": 0,
                },
            )
            if entry["status"] == "done":
                continue

            channel_file = channels_dir / f"{cid}.jsonl"
            while not entry["history_done"]:
                batch, next_cursor = _fetch_history_page(
                    client,
                    cid,
                    oldest=range_oldest,
                    latest=range_latest,
                    cursor=entry["cursor"],
                )
                if batch:
                    rows = [
                        {
                            "conversation_id": cid,
                            "conversation_label": meta["label"],
                            "conversation_kind": meta["kind"],
                            "captured_via": "history",
                            "parent_ts": None,
                            "message": message,
                        }
                        for message in batch
                    ]
                    write_jsonl(channel_file, rows, append=True, durable=True)
                    entry["messages_written"] = int(entry.get("messages_written", 0)) + len(rows)
                entry["pages"] = int(entry.get("pages", 0)) + 1
                entry["cursor"] = next_cursor
                entry["history_done"] = next_cursor is None
                save_progress()

            threads_done = set(entry.get("threads_done") or [])
            if channel_file.exists():
                parent_ts_list: list[str] = []
                seen_parents: set[str] = set()
                for row in read_jsonl(channel_file):
                    if row.get("captured_via") != "history":
                        continue
                    message = row["message"]
                    if should_expand_thread(message):
                        parent_ts = str(message["ts"])
                        if parent_ts not in seen_parents:
                            seen_parents.add(parent_ts)
                            parent_ts_list.append(parent_ts)
                parent_ts_list.sort(key=ts_sort_key)

                for parent_ts in parent_ts_list:
                    if parent_ts in threads_done:
                        continue
                    replies = [
                        reply
                        for reply in client.fetch_replies(cid, ts=parent_ts)
                        if reply.get("ts") != parent_ts
                    ]
                    replies.sort(key=lambda reply: ts_sort_key(reply.get("ts")))
                    if replies:
                        reply_rows = [
                            {
                                "conversation_id": cid,
                                "conversation_label": meta["label"],
                                "conversation_kind": meta["kind"],
                                "captured_via": "thread",
                                "parent_ts": parent_ts,
                                "message": reply,
                            }
                            for reply in replies
                        ]
                        write_jsonl(channel_file, reply_rows, append=True, durable=True)
                        entry["messages_written"] = int(entry.get("messages_written", 0)) + len(
                            reply_rows
                        )
                    threads_done.add(parent_ts)
                    entry["threads_done"] = sorted(threads_done, key=ts_sort_key)
                    save_progress()

            entry["status"] = "done"
            save_progress()
            if progress_cb is not None:
                progress_cb(
                    f"[{index}/{checked}] {cid} ({meta['label']}): "
                    f"pages={entry['pages']} msgs={entry['messages_written']} "
                    f"threads={len(threads_done)}"
                )

        # Bucket all channel messages into local dates within [range_oldest, range_latest].
        if by_day_dir.exists():
            shutil.rmtree(by_day_dir)
        by_day_dir.mkdir(parents=True, exist_ok=True)
        day_set = set(days)
        oldest_dec = Decimal(range_oldest)
        latest_dec = Decimal(range_latest)
        buckets: dict[str, list[dict[str, Any]]] = {}
        buffered = 0

        def flush_buckets() -> None:
            nonlocal buffered
            for day_key, rows in buckets.items():
                if rows:
                    write_jsonl(by_day_dir / f"{day_key}.jsonl", rows, append=True)
            buckets.clear()
            buffered = 0

        for conv in selected_conversations:
            cid = str(conv["id"])
            channel_file = channels_dir / f"{cid}.jsonl"
            if not channel_file.exists():
                continue
            for row in read_jsonl(channel_file):
                ts_value = row["message"].get("ts")
                if not ts_value:
                    continue
                ts_dec = Decimal(str(ts_value))
                if not (oldest_dec <= ts_dec <= latest_dec):
                    continue
                day_key = _day_for_slack_ts(str(ts_value), timezone_name)
                if day_key not in day_set:
                    continue
                buckets.setdefault(day_key, []).append(row)
                buffered += 1
                if buffered >= 10000:
                    flush_buckets()
        flush_buckets()

        results: list[dict[str, Any]] = []
        for idx, day in enumerate(days, start=1):
            saved = cached[day]
            if saved is not None:
                row = {**saved, "reused": True}
            else:
                lower, upper = day_bounds(day, timezone_name)
                day_oldest = f"{lower.timestamp():.6f}"
                day_latest = f"{Decimal(str(upper.timestamp())) - Decimal('0.000001'):.6f}"
                day_file = by_day_dir / f"{day}.jsonl"
                raw_rows = read_jsonl(day_file) if day_file.exists() else []
                day_messages = merge_message_rows(
                    [],
                    [
                        item
                        for item in raw_rows
                        if Decimal(day_oldest)
                        <= Decimal(item["message"]["ts"])
                        <= Decimal(day_latest)
                    ],
                )
                top_counts: dict[str, int] = {}
                for item in day_messages:
                    if item.get("captured_via") == "history":
                        cid = str(item["conversation_id"])
                        top_counts[cid] = top_counts.get(cid, 0) + 1
                active_ids = {str(item["conversation_id"]) for item in day_messages}
                day_conversations = sorted(
                    [
                        {
                            **conversation_meta[cid],
                            "top_level_message_count": top_counts.get(cid, 0),
                        }
                        for cid in active_ids
                    ],
                    key=lambda item: (item["label"], item["id"]),
                )
                collection_stats = {
                    "total_listed": total_listed,
                    "checked": checked,
                    "active": len(day_conversations),
                    "skipped_archived": skipped_archived,
                    "top_level_messages": sum(
                        1 for item in day_messages if item.get("captured_via") == "history"
                    ),
                    "stored_messages": len(day_messages),
                    "threads_expanded": len(
                        {
                            (item["conversation_id"], str(item["parent_ts"]))
                            for item in day_messages
                            if item.get("captured_via") == "thread"
                            and item.get("parent_ts") is not None
                        }
                    ),
                }
                row = _publish_day_bundle(
                    output,
                    day=day,
                    account=account,
                    options=options,
                    oldest=day_oldest,
                    latest=day_latest,
                    auth=plan["auth"],
                    users=user_lookup,
                    user_profiles=user_profiles,
                    conversations=day_conversations,
                    messages=day_messages,
                    collection_stats=collection_stats,
                    workspace=workspace,
                )
            jobs[day] = row
            results.append(row)
            if idx % 100 == 0 or idx == len(days):
                write_jsonl(state, [jobs[key] for key in sorted(jobs)])

        shutil.rmtree(state_dir, ignore_errors=True)
        return results
