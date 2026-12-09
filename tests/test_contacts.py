import json
import sqlite3

from recall.connectors.contacts import parse_vcard, sync_contacts
from recall.entities.storage import upsert_identities, upsert_persons
from recall.search import build_index, search
from recall.storage.paths import RecallPaths


def _identity(identity_id, source, kind, value, person_id=None):
    return {
        "identity_id": identity_id,
        "person_id": person_id,
        "source": source,
        "kind": kind,
        "value": value,
        "label": None,
        "is_primary": False,
        "status": "active",
        "valid_from": None,
        "valid_to": None,
        "created_at": "2026-12-01T00:00:00Z",
    }


def _card(name, *lines, uid=None):
    body = "\r\n".join(["BEGIN:VCARD", "VERSION:3.0", f"FN:{name}", *lines, "END:VCARD"])
    return body.replace("UID:-", f"UID:{uid}") if uid else body


def test_parse_vcard_unfolds_normalizes_and_skips_cards_without_handles():
    text = _card(
        "Connie\\, Sheppard",
        "item1.TEL;type=CELL:(403) 470-",
        " 1512",
        "TEL:tel:+1-587-891-6434",
        "EMAIL;type=INTERNET:Connies@Live.ca",
        "UID:abc",
    )
    card = parse_vcard(text, "fallback")
    assert card.name == "Connie, Sheppard" and card.uid == "abc"
    assert card.phones == ("+14034701512", "+15878916434")
    assert card.emails == ("connies@live.ca",)
    assert parse_vcard(_card("No Handles"), "x") is None
    assert parse_vcard("BEGIN:VCARD\r\nTEL:4035550100\r\nEND:VCARD", "x") is None


def test_contacts_name_imessage_numbers_and_join_existing_people(tmp_path):
    paths = RecallPaths.from_root(tmp_path / "archive")
    upsert_persons(
        paths,
        [{"person_id": "person_ness", "display_name": "Janessa Suderman", "created_at": "x"}],
    )
    upsert_identities(
        paths,
        [
            _identity("bb_connie", "bluebubbles", "phone", "+14034701512"),
            _identity("bb_landline", "bluebubbles", "phone", "+14035550100"),
            _identity("mail_ness", "email", "email", "dawniness@hotmail.com", "person_ness"),
            _identity("bb_ness", "bluebubbles", "email", "dawniness@hotmail.com"),
        ],
    )
    book = tmp_path / "contacts"
    book.mkdir()
    (book / "connie.vcf").write_text(_card("Connie Sheppard", "TEL:403-470-1512", "TEL:4035550100"))
    (book / "luke.vcf").write_text(_card("Luke Sheppard", "TEL:(403) 555-0100"))
    (book / "ness.vcf").write_text(_card("Ness", "EMAIL:dawniness@hotmail.com"))

    first = sync_contacts(paths, book)
    second = sync_contacts(paths, book)

    assert (first.cards, first.persons_created, first.persons_joined) == (3, 2, 1)
    assert second.persons_created == 0 and second.identities_bound == 0
    with sqlite3.connect(paths.database) as db:
        bound = dict(db.execute("select identity_id, person_id from identities"))
        names = dict(db.execute("select person_id, display_name from persons"))
    assert names[bound["bb_connie"]] == "Connie Sheppard"
    # The landline is on two cards, so it names neither person.
    assert bound["bb_landline"] is None
    # Ness's card joins the person Janessa's address already belongs to.
    assert bound["bb_ness"] == "person_ness" and names["person_ness"] == "Janessa Suderman"

    row = {
        "event_id": "evt_1",
        "date": "2026-12-01",
        "timestamp": "2026-12-01T18:00:00Z",
        "source": "bluebubbles",
        "kind": "message",
        "account": "personal",
        "text": "Supper at six",
        "sender_identity_id": "bb_connie",
        "participant_identity_ids": ["bb_connie"],
        "raw_ref": {"source": "bluebubbles", "path": "data/raw/x.jsonl", "locator": {"line": 1}},
    }
    day = paths.normalized_event_path("2026-12-01")
    day.parent.mkdir(parents=True, exist_ok=True)
    day.write_text(json.dumps(row) + "\n")
    index = paths.derived / "search.sqlite3"
    build_index([paths], index)
    # The contact's name is shown first and is searchable.
    (result,) = search(index, "Connie")
    assert result["people"][0]["labels"][0] == "Connie Sheppard"
