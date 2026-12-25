"""Versioned default event selection for bounded journal model input."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path

from recall.normalize.rebuild import PHOTO_SOURCES
from recall.photos.caption import PER_DAY, sample
from recall.synthesize.journal import _json, _load_packet, model_event, model_input

RULE = "default-v4"
# Checked in order; the first matching tag names the omission reason.
DROPPED_EMAIL_TAGS = ("bulk", "marketing", "automated", "transactional", "empty_body")
# The default rule omits likely credentials. A dropped event stays in the packet.
CREDENTIAL_LIKE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|passcode|api[ _-]?key|secret[ _-]?key|access[ _-]?token"
    r"|client[ _-]?secret)\b\s*[:=]\s*\S{4,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bsk-[A-Za-z0-9_-]{20,}"
    r"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def _credential_like(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            _credential_like(f"{key}={item}" if type(item) in (str, int, float) else item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_credential_like(item) for item in value)
    return isinstance(value, str) and CREDENTIAL_LIKE.search(value) is not None


def default_selection(
    directory: Path,
    *,
    max_bytes: int,
    measure: Callable[[str], int] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Keep non-email evidence and personal mail; drop the largest mail first to fit.

    Drops credential-like text from any source and never truncates text. Keeps at most
    PER_DAY photos of each photo source: described, favorite and named ones first, then
    an even spread. When the remaining email is gone and the day still does not fit,
    drops photos and then the largest other events, so a busy chat day degrades instead
    of failing. Raises only when no selection fits. ``measure`` sizes the request
    actually sent; by default that is the encoded view.
    """
    _, events = _load_packet(directory)
    omitted: dict[str, str] = {}
    kept = []
    for event in events:
        row = model_event(event)
        tags = set(row.get("tags") or [])
        reason = next((tag for tag in DROPPED_EMAIL_TAGS if tag in tags), None)
        if _credential_like(row):
            omitted[row["event_id"]] = "credential_like"
        elif row["source"] == "email" and reason is not None:
            omitted[row["event_id"]] = f"email:{reason}"
        else:
            kept.append(row)

    for source in PHOTO_SOURCES:
        photos = [row for row in kept if row["source"] == source]
        chosen = {
            row["event_id"]
            for row in sample(
                photos,
                key=lambda row: (row["timestamp"], row["event_id"]),
                first=lambda row: any(
                    (row.get("raw_fragment") or {}).get(name)
                    for name in ("captioned", "favorite", "people")
                ),
                limit=PER_DAY,
            )
        }
        for row in photos:
            if row["event_id"] not in chosen:
                omitted[row["event_id"]] = "photo_sample"

    def size_of(selected: list[str]) -> int:
        content, summary = model_input(directory, event_ids=selected, max_bytes=sys.maxsize)
        return summary["bytes"] if measure is None else measure(content)

    kept = [row for row in kept if row["event_id"] not in omitted]
    ids = [row["event_id"] for row in kept]
    if not ids:
        raise ValueError(f"{RULE} selection left no eligible events")
    size = size_of(ids)
    if size <= max_bytes:
        return ids, dict(sorted(omitted.items()))

    # The packet encoder escapes non-ASCII characters. Rank only the fields it sends.
    rank = {"email": 2, **dict.fromkeys(PHOTO_SOURCES, 1)}
    kept.sort(key=lambda row: (rank.get(row["source"], 0), len(_json(row)), row["event_id"]))
    # Each omission removes an event and its marker, leaving just its ID. Find the
    # largest prefix that fits without re-reading the whole packet for every drop.
    low, high = 0, len(kept)
    while high - low > 1:
        middle = (low + high) // 2
        size = size_of([row["event_id"] for row in kept[:middle]])
        if size <= max_bytes:
            low = middle
        else:
            high = middle
    if not low:
        raise ValueError(f"{RULE} selection still uses {size} bytes; budget is {max_bytes}")
    omitted.update((row["event_id"], "over_budget") for row in kept[low:])
    return [key for key in ids if key not in omitted], dict(sorted(omitted.items()))
