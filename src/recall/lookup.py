"""Read-only recall packets. Identity labels are observations, not person merges."""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

from recall.search import _owned, _read_only, render_results, search, search_bounds
from recall.synthesize.org import _literal


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _snapshot(index: Path) -> tuple[int, int, int, int]:
    stat = index.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _start(index: Path, kind: str, query: str, scope: dict[str, Any]) -> tuple[dict, dict]:
    before = _snapshot(index)
    with closing(_read_only(index)) as db:
        _owned(db)
        labels: dict[str, set[str]] = {}
        try:
            manifest = json.loads(
                db.execute("SELECT value FROM metadata WHERE key='inputs'").fetchone()[0]
            )
            roots = manifest["roots"]
            if kind == "person":
                labels = {
                    key: set()
                    for (key,) in db.execute("SELECT DISTINCT identity_id FROM event_identities")
                }
                for observations in manifest["identity_labels"].values():
                    for identity, values in observations.items():
                        if identity in labels:
                            labels[identity].update(values)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            raise ValueError("Invalid Recall search input metadata; rebuild the index") from exc
        # Count distinct events, not calendar-day observations of the same event.
        rows = db.execute(
            "SELECT e.source,min(d.date),max(d.date),count(DISTINCT e.event_id),"
            "count(DISTINCT CASE WHEN (? IS NULL OR d.date >= ?) "
            "AND (? IS NULL OR d.date <= ?) THEN e.event_id END) "
            "FROM events e JOIN event_dates d ON d.event_id=e.event_id GROUP BY e.source",
            (scope["from"], scope["from"], scope["to"], scope["to"]),
        )
        indexed = {
            source: {
                "source": source,
                "first_date": first,
                "last_date": last,
                "events": total,
                "events_in_scope": scoped,
            }
            for source, first, last, total, scoped in rows
        }
        selected = sorted(set(scope["sources"]) or indexed)
        indexed_sources = [
            indexed.get(
                source,
                {
                    "source": source,
                    "first_date": None,
                    "last_date": None,
                    "events": 0,
                    "events_in_scope": 0,
                },
            )
            for source in selected
        ]
    packet = {
        "kind": kind,
        "query": query,
        "scope": scope,
        "index": str(index.resolve()),
        "input_roots": roots,
        "indexed_sources": indexed_sources,
        "note": "Captured evidence only. Labels do not confirm a person, relationship, "
        "last real interaction, attendance, or project completion. "
        "Indexed date bounds do not prove complete capture or current source freshness.",
        "_snapshot": before,
    }
    return packet, {key: sorted(values) for key, values in labels.items()}


def _finish(index: Path, packet: dict) -> dict:
    # Index rebuilds use atomic replacement. Do not return a mixed-snapshot packet.
    if _snapshot(index) != packet.pop("_snapshot"):
        raise ValueError("Search index changed during lookup; retry the request")
    return packet


def person(
    index: Path,
    name: str = "",
    *,
    identity: str | None = None,
    first: str | None = None,
    last: str | None = None,
    sources: list[str] | None = None,
    limit: int = 10,
) -> dict:
    if not identity and not _words(name):
        raise ValueError("Provide a name or --identity")
    first, last = search_bounds(first, last, limit)
    scope = {"from": first, "to": last, "sources": sources or [], "recent_limit": limit}
    packet, labels = _start(index, "person", name, scope)
    with closing(_read_only(index)) as db:
        people = dict(db.execute("SELECT identity_id,name FROM identity_people"))
        counts = dict(
            db.execute("SELECT identity_id,count(*) FROM event_identities GROUP BY identity_id")
        )
    if identity:
        identities = [identity] if identity in labels else []
    else:
        words = _words(name)
        named = {key for key in labels if words <= _words(people.get(key, ""))}
        identities = [
            key
            for key, values in labels.items()
            if key in named or any(words <= _words(value) for value in values)
        ]
        # People Recall resolved to that name first, then the busiest identities. A label
        # alone can be a form someone filled in with another person's address.
        identities.sort(key=lambda key: (key not in named, -counts.get(key, 0), key))
    packet["matched_identities"] = len(identities)
    packet["ambiguous"] = len(identities) > 1
    # Select an exact identity to look beyond the first 20 candidates.
    packet["candidates_truncated"] = len(identities) > 20
    packet["candidates"] = []
    options: dict[str, Any] = {"first": first, "last": last, "sources": sources}
    for key in identities[:20]:
        recent = search(index, identity=key, limit=limit, **options)
        earliest = search(index, identity=key, limit=1, oldest=True, **options)
        packet["candidates"].append(
            {
                "identity_id": key,
                "person": people.get(key),
                "events": counts.get(key, 0),
                "observed_labels": labels.get(key, []),
                "first_captured": earliest[0] if earliest else None,
                "last_captured": recent[0] if recent else None,
                "recent": recent,
            }
        )
    packet["unlinked_name_mentions"] = []
    if not identities and name.strip() and not identity:
        packet["unlinked_name_mentions"] = search(index, name, limit=limit, **options)
    return _finish(index, packet)


def project(
    index: Path,
    text: str,
    *,
    first: str | None = None,
    last: str | None = None,
    sources: list[str] | None = None,
    limit: int = 20,
) -> dict:
    if not _words(text):
        raise ValueError("Provide project words to match")
    first, last = search_bounds(first, last, limit)
    scope = {"from": first, "to": last, "sources": sources or [], "recent_limit": limit}
    packet, _ = _start(index, "project", text, scope)
    recent = search(index, text, first=first, last=last, sources=sources, limit=limit)
    earliest = search(index, text, first=first, last=last, sources=sources, limit=1, oldest=True)
    packet.update(
        first_captured=earliest[0] if earliest else None,
        last_captured=recent[0] if recent else None,
        recent=recent,
    )
    return _finish(index, packet)


def render_packet(packet: dict, *, org: bool = False) -> str:
    lines = ["#+TITLE: Recall context", "", "* Recall context"] if org else []
    lines += [_literal(packet["query"]).rstrip(), packet["note"], ""]
    lines.append("Indexed evidence by source:")
    if not packet["indexed_sources"]:
        lines.append("No indexed evidence.")
    for source in packet["indexed_sources"]:
        bounds = (
            f"{source['first_date']} through {source['last_date']}"
            if source["events"]
            else "no indexed evidence"
        )
        lines.append(
            _literal(
                f"{source['source']}: {bounds}; {source['events']} indexed events; "
                f"{source['events_in_scope']} events in selected date scope."
            ).rstrip()
        )
    lines.append("")
    if packet["kind"] == "person":
        lines.append(f"Matched identities: {packet['matched_identities']}. No candidates merged.")
        if packet["candidates_truncated"]:
            lines.append("Only 20 candidates shown. Select --identity for an exact lookup.")
        sections = packet["candidates"]
        if packet["unlinked_name_mentions"]:
            lines.append("** Unlinked name mentions" if org else "Unlinked name mentions")
            lines.append(
                "These records mention the name; no sender or participant is identified as it."
            )
            lines.append(
                render_results(packet["unlinked_name_mentions"], org=org, header=False, level=3)
            )
    else:
        if org:
            lines.append("** Project matches")
        sections = [packet]
    for number, item in enumerate(sections, 1):
        if packet["kind"] == "person":
            lines.append(f"** Candidate {number}" if org else f"Candidate {number}")
            lines.append(_literal(item["identity_id"]).rstrip())
            if item["person"]:
                lines.append(_literal(f"Resolved person: {item['person']}").rstrip())
            lines.append(_literal(f"Indexed events: {item['events']}").rstrip())
            lines.append(
                _literal("Observed labels: " + ", ".join(item["observed_labels"])).rstrip()
            )
        if not item["last_captured"]:
            lines.append("No captured evidence in the selected scope.")
            continue
        for label, rows in (
            ("First captured evidence in scope", [item["first_captured"]]),
            ("Recent captured evidence, newest first", item["recent"]),
        ):
            lines.append(f"*** {label}" if org else label)
            lines.append(render_results(rows, org=org, header=False, level=4))
    return "\n".join(lines) + "\n"
