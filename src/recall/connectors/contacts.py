"""Name people from a local vCard address book, such as vdirsyncer's CardDAV copy.

Each card becomes a person with contact identities for its phones and emails.
A card whose handle already belongs to exactly one person from another source
(Telegram, a manual rule) joins that person instead of duplicating it. Exact
matching then binds iMessage, email and other identities with the same handle.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa

from recall.entities.resolve import match_entities, norm_phone
from recall.entities.storage import upsert_identities, upsert_persons
from recall.storage.db import create_engine, ensure_schema, identities
from recall.storage.paths import RecallPaths

PERSON_PREFIX = "person_contact_"


@dataclass(frozen=True, slots=True)
class Card:
    uid: str
    name: str
    phones: tuple[str, ...]
    emails: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContactsSyncResult:
    cards: int
    persons_created: int
    persons_joined: int
    identities: int
    identities_bound: int


def default_directory() -> Path:
    return Path.home() / ".local/share/contacts"


def _unescape(value: str) -> str:
    return value.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").strip()


def parse_vcard(text: str, fallback_uid: str) -> Card | None:
    """The name, phones and emails of one vCard; None without a name or handle."""
    lines = text.replace("\r\n", "\n").replace("\n ", "").replace("\n\t", "").split("\n")
    uid, name, phones, emails = fallback_uid, "", [], []
    for line in lines:
        key, sep, value = line.partition(":")
        if not sep:
            continue
        prop = key.split(";")[0].split(".")[-1].upper()
        if prop == "FN":
            name = _unescape(value)
        elif prop == "UID" and value.strip():
            uid = value.strip()
        elif prop == "TEL" and (phone := norm_phone(value.removeprefix("tel:"))):
            phones.append(phone)
        elif prop == "EMAIL" and "@" in value:
            emails.append(value.strip().lower())
    if not name or not (phones or emails):
        return None
    return Card(uid, name, tuple(dict.fromkeys(phones)), tuple(dict.fromkeys(emails)))


def load_cards(directory: Path) -> list[Card]:
    cards = []
    for path in sorted(directory.rglob("*.vcf")):
        card = parse_vcard(path.read_text(encoding="utf-8", errors="replace"), path.stem)
        if card is not None:
            cards.append(card)
    return cards


def _bucket(kind: str, value: str) -> tuple[str, str] | None:
    if kind == "email":
        return ("email", value.strip().lower())
    if kind in {"phone", "phone_number"}:
        return ("phone", norm_phone(value))
    return None


def sync_contacts(paths: RecallPaths, directory: Path) -> ContactsSyncResult:
    cards = load_cards(directory)
    engine = create_engine(paths)
    ensure_schema(engine)
    owners: dict[tuple[str, str], set[str]] = {}
    with engine.connect() as connection:
        known = set(connection.execute(sa.text("SELECT person_id FROM persons")).scalars())
        unbound_before = connection.execute(
            sa.select(sa.func.count()).where(identities.c.person_id.is_(None))
        ).scalar_one()
        for row in connection.execute(
            sa.select(identities.c.kind, identities.c.value, identities.c.person_id).where(
                identities.c.person_id.is_not(None)
            )
        ):
            # People the address book made itself do not decide which person a card joins.
            if row.person_id.startswith(PERSON_PREFIX):
                continue
            if bucket := _bucket(row.kind, row.value):
                owners.setdefault(bucket, set()).add(row.person_id)

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    person_rows, identity_rows = [], []
    created = joined = 0
    for card in cards:
        handles = [("phone", phone) for phone in card.phones]
        handles += [("email", email) for email in card.emails]
        found = set().union(*(owners.get(_bucket(*handle), set()) for handle in handles))
        if len(found) == 1:
            person_id = next(iter(found))
            joined += 1
        else:
            digest = hashlib.sha256(card.uid.encode()).hexdigest()[:16]
            person_id = PERSON_PREFIX + digest
            created += person_id not in known
            person_rows.append(
                {"person_id": person_id, "display_name": card.name, "created_at": now}
            )
        for kind, value in handles:
            digest = hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:16]
            identity_rows.append(
                {
                    "identity_id": f"ident_contacts_{kind}_{digest}",
                    "person_id": person_id,
                    "source": "contacts",
                    "kind": kind,
                    "value": value,
                    "label": f"Contact {kind}",
                    "is_primary": False,
                    "status": "active",
                    "valid_from": None,
                    "valid_to": None,
                    "created_at": now,
                }
            )
    # Two cards sharing a number (a household landline) leave it to neither person.
    counts: dict[str, set[str]] = {}
    for row in identity_rows:
        counts.setdefault(row["identity_id"], set()).add(row["person_id"])
    identity_rows = [row for row in identity_rows if len(counts[row["identity_id"]]) == 1]
    upsert_persons(paths, person_rows)
    upsert_identities(paths, list({row["identity_id"]: row for row in identity_rows}.values()))
    match_entities(paths)
    with engine.connect() as connection:
        unbound_after = connection.execute(
            sa.select(sa.func.count()).where(identities.c.person_id.is_(None))
        ).scalar_one()
    engine.dispose()
    return ContactsSyncResult(
        cards=len(cards),
        persons_created=created,
        persons_joined=joined,
        identities=len({row["identity_id"] for row in identity_rows}),
        identities_bound=unbound_before - unbound_after,
    )
