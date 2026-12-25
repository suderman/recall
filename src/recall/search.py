"""A rebuildable local index over normalized evidence and observed identity labels."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import date
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from recall.connectors.email.normalize import _identity_id as email_identity_id
from recall.entities.observations import LABELS_PATH
from recall.entities.observations import observed_labels as read_identity_labels
from recall.normalize.time import event_datetime
from recall.storage.paths import RecallPaths
from recall.storage.references import normalized_citation, raw_reference, resolve_reference
from recall.synthesize.org import _file_link, _literal

FORMAT = "recall-search-v2"
OLDER_FORMATS = {"recall-search-v1"}
COLUMNS = (
    "event_id,date,timestamp,instant,source,account,title,text,labels,details,event_json,path,line"
)
SCHEMA = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events(
 event_id TEXT UNIQUE NOT NULL, date TEXT, timestamp TEXT, instant REAL,
 source TEXT, account TEXT, title TEXT, text TEXT, labels TEXT, details TEXT,
 event_json TEXT, path TEXT, line INTEGER
);
CREATE TABLE event_dates(event_id TEXT, date TEXT, PRIMARY KEY(event_id,date));
CREATE TABLE event_identities(event_id TEXT, identity_id TEXT,
 PRIMARY KEY(event_id,identity_id));
CREATE TABLE identity_labels(identity_id TEXT, label TEXT, PRIMARY KEY(identity_id,label));
CREATE TABLE identity_people(identity_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE INDEX events_time ON events(instant);
CREATE INDEX dates_lookup ON event_dates(date,event_id);
CREATE INDEX identities_lookup ON event_identities(identity_id,event_id);
CREATE VIRTUAL TABLE events_fts USING fts5(title,text,labels,details,
 content='events',content_rowid='rowid');
"""


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _identity_people(database: Path) -> dict[str, str]:
    """Display names bound to identities, separate from observed aliases."""
    if not database.is_file():
        return {}
    with closing(_read_only(database)) as db:
        tables = {
            name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"identities", "persons"} <= tables:
            return {}
        return dict(
            db.execute(
                "SELECT i.identity_id, p.display_name FROM identities i "
                "JOIN persons p ON p.person_id = i.person_id"
            )
        )


def _owned(connection: sqlite3.Connection, *, replacing: bool = False) -> None:
    """Refuse a database this module did not write; a rebuild also replaces older formats."""
    row = connection.execute("SELECT value FROM metadata WHERE key='format'").fetchone()
    if row == (FORMAT,):
        return
    if replacing and row and row[0] in OLDER_FORMATS:
        return
    if row and row[0] in OLDER_FORMATS:
        raise ValueError("Search index is an older format; run `recall search index` to rebuild it")
    raise ValueError("Not a Recall search index")


def build_index(
    roots: list[RecallPaths],
    index: Path | None = None,
) -> dict[str, Any]:
    """Overlay exact IDs; retain observed calendar days across partial input roots."""
    if not roots:
        raise ValueError("At least one input root is required")
    target = (index or roots[0].derived / "search.sqlite3").expanduser().resolve()
    if not target.is_relative_to(roots[0].derived.resolve()) or target.suffix != ".sqlite3":
        raise ValueError(
            "Search index must be a .sqlite3 file beneath the primary derived directory"
        )
    for paths in roots:
        if any(
            target.is_relative_to(part)
            for part in (
                paths.raw,
                paths.normalized,
                paths.artifacts,
                paths.state,
                paths.entities,
                paths.config,
            )
        ):
            raise ValueError("Search output must not replace source evidence or operational state")
    files = [
        (paths, path) for paths in roots for path in sorted(paths.normalized.glob("*/*.jsonl"))
    ]
    if not files:
        raise ValueError("No normalized event files found; previous index was not changed")
    target.parent.mkdir(parents=True, exist_ok=True)
    with (target.parent / (target.name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another search index rebuild is running") from exc
        if target.exists():
            with closing(_read_only(target)) as old:
                _owned(old, replacing=True)
        handle, name = tempfile.mkstemp(prefix=".search-", suffix=".sqlite3", dir=target.parent)
        os.close(handle)
        temporary = Path(name)
        inputs: dict[str, str] = {}
        try:
            with closing(sqlite3.connect(temporary)) as connection:
                connection.executescript(SCHEMA)
                connection.execute("INSERT INTO metadata VALUES('format',?)", (FORMAT,))
                for paths in roots:
                    snapshot = paths.state / LABELS_PATH
                    if snapshot.exists():
                        inputs[str(snapshot)] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
                labels_by_root = {paths.root: read_identity_labels(paths) for paths in roots}
                observed_labels: dict[str, set[str]] = {}
                for labels in labels_by_root.values():
                    for identity, values in labels.items():
                        observed_labels.setdefault(identity, set()).update(values)
                people: dict[str, str] = {}
                for paths in roots:
                    people.update(_identity_people(paths.database))
                for identity, name in people.items():
                    observed_labels.setdefault(identity, set()).add(name)
                connection.executemany("INSERT INTO identity_people VALUES(?,?)", people.items())
                connection.executemany(
                    "INSERT INTO identity_labels VALUES(?,?)",
                    [(key, value) for key, values in observed_labels.items() for value in values],
                )
                columns = COLUMNS.split(",")
                assignments = ",".join(f"{key}=excluded.{key}" for key in columns[1:])
                sql = f"INSERT INTO events({COLUMNS}) VALUES({','.join('?' for _ in columns)}) "
                sql += "ON CONFLICT(event_id) DO UPDATE SET " + assignments
                seen_in_root: set[str] = set()
                current_root = None
                for paths, path in files:
                    if current_root != paths.root:
                        seen_in_root.clear()
                        current_root = paths.root
                    date.fromisoformat(path.stem)
                    data = path.read_bytes()
                    inputs[str(path)] = hashlib.sha256(data).hexdigest()
                    for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line)
                            if row["date"] != path.stem or not row["event_id"]:
                                raise ValueError("Event ID or partition mismatch")
                            instant = event_datetime(row["timestamp"]).timestamp()
                        except (ValueError, KeyError, TypeError) as exc:
                            raise ValueError(
                                f"Invalid normalized event at {path}:{number}: {exc}"
                            ) from exc
                        identities = sorted(
                            set(
                                filter(
                                    None,
                                    [
                                        row.get("sender_identity_id"),
                                        *row.get("participant_identity_ids", []),
                                    ],
                                )
                            )
                        )
                        labels = sorted(
                            {
                                value
                                for identity in identities
                                for value in observed_labels.get(identity, set())
                            }
                        )
                        raw = row.get("raw_fragment") or {}
                        values = (
                            row["event_id"],
                            row["date"],
                            row["timestamp"],
                            instant,
                            row["source"],
                            row.get("account"),
                            row.get("conversation_label") or "",
                            row.get("text") or "",
                            "\n".join(labels),
                            json.dumps(raw, ensure_ascii=False),
                            json.dumps(row, ensure_ascii=False),
                            str(path),
                            number,
                        )
                        connection.execute(sql, values)
                        key = row["event_id"]
                        if key not in seen_in_root and row["kind"] != "calendar_event":
                            connection.execute(
                                "DELETE FROM event_dates WHERE event_id=?", (row["event_id"],)
                            )
                            seen_in_root.add(key)
                        connection.execute(
                            "INSERT OR IGNORE INTO event_dates VALUES(?,?)",
                            (row["event_id"], row["date"]),
                        )
                        connection.execute(
                            "DELETE FROM event_identities WHERE event_id=?", (row["event_id"],)
                        )
                        connection.executemany(
                            "INSERT INTO event_identities VALUES(?,?)",
                            [(row["event_id"], identity) for identity in identities],
                        )
                connection.execute(
                    "INSERT INTO events_fts(rowid,title,text,labels,details) "
                    "SELECT rowid,title,text,labels,details FROM events"
                )
                manifest = {
                    "roots": [str(paths.root) for paths in roots],
                    "inputs": inputs,
                    "identity_labels": {
                        str(root): values for root, values in labels_by_root.items()
                    },
                }
                connection.execute(
                    "INSERT INTO metadata VALUES('inputs',?)", (json.dumps(manifest),)
                )
                count = connection.execute("SELECT count(*) FROM events").fetchone()[0]
                connection.commit()
            for path, checksum in inputs.items():
                if hashlib.sha256(Path(path).read_bytes()).hexdigest() != checksum:
                    raise ValueError(f"Input changed during indexing: {path}; rebuild again")
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            return {"index": str(target), "events": count, "files": len(files)}
        finally:
            temporary.unlink(missing_ok=True)


def index_status(index: Path) -> dict[str, Any]:
    """Compare the frozen index manifest with current inputs, without rebuilding."""
    report: dict[str, Any] = {
        "index": str(index),
        "status": "unverifiable",
        "roots": [],
        "inputs": [],
        "added_inputs": [],
        "identity_people": "unverifiable",
        "sources": [],
        "errors": [],
        "note": "Unchanged indexed inputs do not prove capture freshness or completeness. "
        "This check does not validate individual citations or raw bytes.",
    }
    try:
        with closing(_read_only(index)) as db:
            db.execute("BEGIN")
            _owned(db)
            manifest = json.loads(
                db.execute("SELECT value FROM metadata WHERE key='inputs'").fetchone()[0]
            )
            roots, inputs, labels = (
                manifest["roots"],
                manifest["inputs"],
                manifest["identity_labels"],
            )
            if (
                not isinstance(roots, list)
                or not roots
                or not all(isinstance(p, str) and Path(p).is_absolute() for p in roots)
                or not isinstance(inputs, dict)
                or not isinstance(labels, dict)
                or set(labels) != set(roots)
                or not all(isinstance(v, dict) for v in labels.values())
                or not all(
                    isinstance(identity, str)
                    and isinstance(values, list)
                    and all(isinstance(value, str) for value in values)
                    for identities in labels.values()
                    for identity, values in identities.items()
                )
                or not all(
                    isinstance(p, str)
                    and Path(p).is_absolute()
                    and isinstance(h, str)
                    and re.fullmatch(r"[0-9a-f]{64}", h)
                    for p, h in inputs.items()
                )
            ):
                raise ValueError("Invalid index manifest")
            indexed_people = dict(db.execute("SELECT identity_id,name FROM identity_people"))
            report["events"] = db.execute("SELECT count(*) FROM events").fetchone()[0]
            report["sources"] = [
                dict(zip(("source", "first_date", "last_date", "events"), row, strict=True))
                for row in db.execute(
                    "SELECT e.source,min(d.date),max(d.date),count(DISTINCT e.event_id) "
                    "FROM events e JOIN event_dates d ON e.event_id=d.event_id "
                    "GROUP BY e.source ORDER BY e.source"
                )
            ]
        recorded_paths = {resolve_reference(Path(p)) for p in inputs}
        current_paths: set[Path] = set()
        people: dict[str, str] = {}
        for root in roots:
            paths = RecallPaths.from_root(resolve_reference(Path(root)))
            item = {
                "recorded_root": root,
                "resolved_root": str(paths.root),
                "status": "available",
                "identity_labels": "unverifiable",
            }
            report["roots"].append(item)
            if not paths.normalized.is_dir():
                item["status"] = "missing"
            else:
                current_paths.update(
                    resolve_reference(p) for p in paths.normalized.glob("*/*.jsonl")
                )
            snapshot = paths.state / LABELS_PATH
            if snapshot.exists():
                current_paths.add(resolve_reference(snapshot))
            try:
                database = resolve_reference(paths.database)
                people.update(_identity_people(database))
                item["identity_labels"] = (
                    "unchanged"
                    if read_identity_labels(
                        paths,
                        database=database,
                        snapshot=resolve_reference(snapshot),
                    )
                    == labels[root]
                    else "changed"
                )
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                item["identity_labels"] = "unverifiable"
        if all(root["identity_labels"] != "unverifiable" for root in report["roots"]):
            report["identity_people"] = "unchanged" if indexed_people == people else "changed"
        report["added_inputs"] = sorted(str(p) for p in current_paths - recorded_paths)
        for recorded, expected in inputs.items():
            physical = resolve_reference(Path(recorded))
            state = "unchanged"
            try:
                with physical.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if actual != expected:
                    state = "changed"
            except FileNotFoundError:
                state = "missing"
            except OSError:
                state = "unreadable"
            report["inputs"].append(
                {"path": recorded, "resolved_path": str(physical), "status": state}
            )
        states = {r["status"] for r in report["inputs"]}
        label_states = {r["identity_labels"] for r in report["roots"]}
        label_states.add(report["identity_people"])
        if "unreadable" in states or "unverifiable" in label_states:
            report["status"] = "unverifiable"
        elif (
            states - {"unchanged"}
            or label_states - {"unchanged"}
            or report["added_inputs"]
            or any(r["status"] != "available" for r in report["roots"])
        ):
            report["status"] = "stale"
        else:
            report["status"] = "unchanged"
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, sqlite3.Error):
        report["status"] = "unverifiable"
        report["errors"].append("Index or input manifest is missing, unreadable or invalid")
    return report


def search_bounds(first: str | None, last: str | None, limit: int) -> tuple[str | None, str | None]:
    if not 1 <= limit <= 500:
        raise ValueError("Search limit must be between 1 and 500")
    first = date.fromisoformat(first).isoformat() if first is not None else None
    last = date.fromisoformat(last).isoformat() if last is not None else None
    if first and last and first > last:
        raise ValueError("Search --from must not follow --to")
    return first, last


def search(
    index: Path,
    text: str = "",
    *,
    first: str | None = None,
    last: str | None = None,
    sources: list[str] | None = None,
    identity: str | None = None,
    limit: int = 20,
    relevance: bool = False,
    oldest: bool = False,
) -> list[dict[str, Any]]:
    first, last = search_bounds(first, last, limit)
    terms = re.findall(r"\w+", text, flags=re.UNICODE)
    if text.strip() and not terms:
        raise ValueError("Search needs at least one word")
    where, parameters = [], []
    if terms:
        where.append("events_fts MATCH ?")
        parameters.append(" AND ".join('"' + term + '"' for term in terms))
    if sources:
        where.append(f"e.source IN ({','.join(['?'] * len(sources))})")
        parameters.extend(sources)
    if identity:
        where.append(
            "EXISTS (SELECT 1 FROM event_identities i "
            "WHERE i.event_id=e.event_id AND i.identity_id=?)"
        )
        parameters.append(identity)
    if first or last:
        conditions = ["d.event_id=e.event_id"]
        for day, comparison in ((first, ">="), (last, "<=")):
            if day:
                conditions.append(f"d.date{comparison}?")
                parameters.append(day)
        where.append("EXISTS (SELECT 1 FROM event_dates d WHERE " + " AND ".join(conditions) + ")")
    join = "JOIN events_fts ON events_fts.rowid=e.rowid" if terms else ""
    snippet = "snippet(events_fts,1,'[',']',' ... ',24)" if terms else "substr(e.text,1,300)"
    time_order = "e.instant ASC,e.event_id" if oldest else "e.instant DESC,e.event_id"
    order = "events_fts.rank," + time_order if relevance and terms else time_order
    sql = f"SELECT e.event_json,e.path,e.line,{snippet} FROM events e {join}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order} LIMIT ?"
    parameters.append(limit)
    with closing(_read_only(index)) as connection:
        _owned(connection)
        rows = connection.execute(sql, parameters).fetchall()
        results = []
        generic = {
            label
            for (label,) in connection.execute(
                "SELECT label FROM identity_labels GROUP BY label HAVING count(*) >= ?",
                (GENERIC_LABEL_IDENTITIES,),
            )
        }
        for stored, path, line, excerpt in rows:
            try:
                event = json.loads(stored)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid stored search event from {path}:{line}") from exc
            days = connection.execute(
                "SELECT date FROM event_dates WHERE event_id=? ORDER BY date", (event["event_id"],)
            )
            normalized, citation_error = normalized_citation(Path(path), line, event)
            raw, raw_error = raw_reference(event, Path(path))
            results.append(
                {
                    "event": event,
                    "normalized_path": path,
                    "resolved_normalized_path": str(normalized),
                    "citation_error": citation_error,
                    "resolved_raw_path": str(raw) if raw is not None else None,
                    "raw_citation_error": raw_error,
                    "line": line,
                    "people": _people(connection, event, terms, generic),
                    "snippet": excerpt,
                    "dates": [day[0] for day in days],
                }
            )
        return results


# A label on this many identities is a kind ("Email address"), not a name.
GENERIC_LABEL_IDENTITIES = 25
LABELS_SHOWN = 2
PEOPLE_SHOWN = 6
HANDLE = re.compile(r"^\S+@\S+$|^\+\d{7,}$|^@\w+$")
# The kind tags connectors store as an identity's label, such as "Slack user ID".
KIND_LABEL = re.compile(
    r"^(BlueBubbles|Contact|Email|Google Messages|Slack|Telegram)( (bot|profile|user|chat))?"
    r" (ID|address|email|handle|phone)$"
)
# Opaque source IDs: Telegram's numbers, Slack's U024FEL01.
SOURCE_ID = re.compile(r"^\d+$|^(?=[A-Z0-9]*\d)[A-Z0-9]{6,}$")


def _header_labels(event: dict[str, Any]) -> dict[str, list[str]]:
    """Names and addresses an email event's own headers give each identity."""
    headers = (event.get("raw_fragment") or {}).get("headers") or {}
    found: dict[str, list[str]] = {}
    values = [str(headers[key]) for key in ("From", "To", "Cc") if headers.get(key)]
    for name, address in getaddresses(values):
        if "@" not in address:
            continue
        labels = found.setdefault(email_identity_id(address), [])
        for label in (name.strip(), address):
            if label and label not in labels:
                labels.append(label)
    return found


def _people(
    connection: sqlite3.Connection, event: dict[str, Any], terms: list[str], generic: set[str]
) -> list[dict[str, Any]]:
    """Each identity on the event, sender first, with the few labels worth reading.

    Email takes names only from the message's own headers: a shared sender such
    as a payment notifier collects other people's names over the years. Other
    labels rank query matches, then names, then addresses, phones and usernames,
    then opaque IDs. Every label stays searchable in the index.
    """
    sender = event.get("sender_identity_id")
    ordered = [sender] if sender else []
    ordered += [i for i in event.get("participant_identity_ids", []) if i and i not in ordered]
    lowered = [term.lower() for term in terms]
    headers = _header_labels(event)
    people = []
    for identity in ordered:
        stored = [
            label
            for (label,) in connection.execute(
                "SELECT label FROM identity_labels WHERE identity_id=? ORDER BY label", (identity,)
            )
            if label not in generic and not KIND_LABEL.match(label)
        ]

        def rank(label: str) -> tuple[int, int, str]:
            if any(term in label.lower() for term in lowered):
                tier = 0
            elif SOURCE_ID.match(label):
                tier = 3
            elif HANDLE.match(label):
                tier = 2
            else:
                tier = 1
            return tier, len(label), label

        if identity in headers:
            labels = headers[identity]
        else:
            labels = sorted(stored, key=rank)
        # A bound person's name leads: an address book or manual rule names them.
        person = connection.execute(
            "SELECT name FROM identity_people WHERE identity_id=?", (identity,)
        ).fetchone()
        if person:
            labels = list(dict.fromkeys([person[0], *labels]))
        people.append(
            {
                "identity_id": identity,
                "role": "sender" if identity == sender else "participant",
                "labels": labels[:LABELS_SHOWN],
                "more_labels": max(0, len(set(stored) | set(labels)) - LABELS_SHOWN),
            }
        )
    return people


def _person(person: dict[str, Any]) -> str:
    text = " / ".join(person["labels"]) or person["identity_id"]
    if person["role"] == "sender":
        text = "from " + text
    return text


def render_results(
    rows: list[dict[str, Any]], *, org: bool = False, header: bool = True, level: int = 2
) -> str:
    lines = (
        [
            "#+TITLE: Recall search results",
            "",
            "Captured evidence, not proof of the last real interaction.",
        ]
        if org and header
        else []
    )
    for number, result in enumerate(rows, 1):
        event = result["event"]
        lines.append(f"{'*' * level} Result {number}" if org else f"Result {number}")
        lines.append(
            _literal(
                f"{event['timestamp']} | {event['source']} | "
                f"{event.get('conversation_label') or event['kind']}"
            ).rstrip()
        )
        lines.append(_literal(result["snippet"]).rstrip())
        if len(result["dates"]) > 1:
            lines.append(_literal("Stored day partitions: " + ", ".join(result["dates"])).rstrip())
        people = result["people"]
        if people:
            shown = [_person(person) for person in people[:PEOPLE_SHOWN]]
            if len(people) > PEOPLE_SHOWN:
                shown.append(f"{len(people) - PEOPLE_SHOWN} more")
            lines.append(_literal("People: " + "; ".join(shown)).rstrip())
        path = Path(result["resolved_normalized_path"])
        if result["citation_error"]:
            lines.append(
                _literal(
                    "Unresolved normalized citation: "
                    + result["citation_error"]
                    + f" at {path}:{result['line']}"
                ).rstrip()
            )
        else:
            lines.append(
                _file_link(path, "Normalized evidence", result["line"])
                if org
                else (f"Evidence: {path}:{result['line']}")
            )
        raw = event.get("raw_ref") or {}
        if raw.get("path"):
            raw_path, raw_error = raw_reference(event, Path(result["normalized_path"]))
            if raw_error:
                lines.append(
                    _literal(f"Unresolved raw citation: {raw_error} at {raw_path}").rstrip()
                )
            elif raw_path is not None:
                locator = (raw.get("locator") or {}).get("line")
                lines.append(
                    _file_link(
                        raw_path,
                        "Original evidence",
                        locator if type(locator) is int else None,
                    )
                    if org
                    else _literal(f"Original evidence: {raw_path}").rstrip()
                )
            elif raw["path"] == "local:khal":
                lines.append(_literal("Calendar locator: " + json.dumps(raw["locator"])).rstrip())
        lines.append("")
    return "\n".join(lines) + "\n"
