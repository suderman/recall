"""Photos in BlueBubbles messages, with fake BlueBubbles, vision and Immich servers."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from test_immich import AVERY, OWNER, FakeImmich, ollama, picture

import recall.normalize.rebuild as replay
from recall.connectors.immich.client import ImmichClient
from recall.connectors.message_photos.capture import capture_message_photos
from recall.photos.caption import PROMPT, evenly, shrink
from recall.photos.places import place_name
from recall.photos.spool import spooled_photo, telegram_spool
from recall.storage.jsonl import read_jsonl, write_jsonl
from recall.storage.paths import RecallPaths

TZ = "America/Edmonton"
DAY = "2026-12-11"


def _gps_jpeg() -> bytes:
    exif = Image.Exif()
    exif[272] = "iPhone 13"
    exif.get_ifd(0x8769).update({36867: "2026:12:11 09:24:00", 36881: "-10:00"})
    exif.get_ifd(0x8825).update({1: "N", 2: (20.0, 45.0, 52.2), 3: "W", 4: (156.0, 26.0, 42.0)})
    buffer = io.BytesIO()
    Image.new("RGB", (80, 60), "navy").save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


def _messages(root: Path, guids: list[str], mime: str = "image/jpeg") -> RecallPaths:
    paths = RecallPaths.from_root(root)
    paths.ensure_directories()
    events, artifacts = [], []
    for guid in guids:
        events.append(
            {
                "event_id": f"evt_{guid}",
                "source": "bluebubbles",
                "account": "personal",
                "timestamp": "2026-12-11T19:25:23Z",
                "conversation_id": "iMessage;+;chat1",
                "conversation_label": "Example Fam",
                "sender_identity_id": "ident_sender",
                "tags": ["message", "bluebubbles", "group"],
            }
        )
        artifacts.append(
            {
                "artifact_id": f"artifact_{guid}",
                "event_ids": [f"evt_{guid}"],
                "mime_type": mime,
                "source_object_id": guid,
            }
        )
    write_jsonl(paths.normalized_event_path(DAY), events)
    write_jsonl(paths.artifact_metadata_path("bluebubbles", DAY), artifacts)
    return paths


def _bluebubbles(images: dict[str, bytes | int], seen: list[str]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        guid = request.url.path.split("/")[-2]
        seen.append(guid)
        answer = images[guid]
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, content=answer)

    return httpx.Client(transport=httpx.MockTransport(handle))


def _capture(archive: RecallPaths, messages: RecallPaths, client: httpx.Client, **options: Any):
    return capture_message_photos(
        archive,
        messages,
        client,
        server_url="http://mac.test:1234",
        password="secret-password",
        days=[DAY],
        **options,
    )


@pytest.fixture
def archive(tmp_path: Path) -> RecallPaths:
    paths = RecallPaths.from_root(tmp_path / "archive")
    paths.ensure_directories()
    return paths


def _replay(archive: RecallPaths, output: Path) -> list[dict[str, Any]]:
    paths = RecallPaths.from_root(output)
    replay.rebuild_range(
        archive, paths, first=DAY, last=DAY, sources=["message-photo"], timezone_name=TZ
    )
    path = paths.normalized_event_path(DAY)
    return read_jsonl(path) if path.exists() else []


def test_a_photo_becomes_a_cited_event_without_its_coordinates_or_bytes(
    tmp_path: Path, archive: RecallPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    where: list[tuple[float, float]] = []
    monkeypatch.setattr(
        "recall.connectors.message_photos.capture.place_name",
        lambda lat, lon: where.append((lat, lon)) or "Exampleton, Hawaii, United States",
    )
    prompts: list[dict[str, Any]] = []
    result = _capture(
        archive,
        _messages(tmp_path / "messages", ["AT_1"]),
        _bluebubbles({"AT_1": _gps_jpeg()}, []),
        captioner=ollama(["Three adults on a beach."], prompts),
    )
    assert dict(result.counts) == {"captioned": 1}
    assert where == [(pytest.approx(20.7645), pytest.approx(-156.445))]
    raw = result.path.read_text()
    for value in ("20.76", "156.4", "secret-password", "latitude"):
        assert value not in raw
    assert not any(path.suffix in {".jpg", ".jpeg"} for path in archive.root.rglob("*"))
    # The model gets the pixels and the fixed prompt, not the file's metadata.
    assert prompts[0]["prompt"] == PROMPT
    sent = Image.open(io.BytesIO(base64.b64decode(prompts[0]["images"][0])))
    assert not sent.getexif()

    (event,) = _replay(archive, tmp_path / "out")
    assert event["text"] == (
        "Photo sent in Example Fam. Taken 2026-12-11 09:24 local time in Exampleton, Hawaii, "
        "United States. Shows (described by a local model): Three adults on a beach."
    )
    assert event["kind"] == "photo" and event["sender_identity_id"] == "ident_sender"
    assert event["timestamp"] == "2026-12-11T19:25:23Z" and "from_me" not in event["tags"]
    assert event["raw_ref"]["path"] == str(result.path)
    assert event["raw_ref"]["locator"] == {"line": 1}


def test_citation_counts_blank_lines_in_the_raw_file(tmp_path: Path, archive: RecallPaths) -> None:
    result = _capture(
        archive, _messages(tmp_path / "messages", ["AT_1"]), _bluebubbles({"AT_1": picture()}, [])
    )
    result.path.write_text("\n" + result.path.read_text())
    (event,) = _replay(archive, tmp_path / "out")
    assert event["raw_ref"]["locator"]["line"] == 2


def test_failed_caption_retry_preserves_the_original_observation(
    tmp_path: Path, archive: RecallPaths
) -> None:
    messages = _messages(tmp_path / "messages", ["AT_1"])
    first = _capture(archive, messages, _bluebubbles({"AT_1": picture()}, []))
    before = first.path.read_bytes()
    _capture(archive, messages, _bluebubbles({"AT_1": b"broken"}, []), captioner=ollama([], []))
    assert first.path.read_bytes() == before
    _capture(
        archive, messages, _bluebubbles({"AT_1": picture()}, []), captioner=ollama(["OK."], [])
    )
    (event,) = _replay(archive, tmp_path / "out")
    assert event["text"].endswith("OK.")


def test_failures_are_retried_and_finished_photos_are_not_fetched_again(
    tmp_path: Path, archive: RecallPaths
) -> None:
    messages = _messages(tmp_path / "messages", ["AT_1", "AT_2", "AT_3"])
    images: dict[str, bytes | int] = {"AT_1": picture(), "AT_2": 500, "AT_3": b"not an image"}
    seen: list[str] = []
    first = _capture(
        archive, messages, _bluebubbles(images, seen), captioner=ollama([503, "Later."], [])
    )
    assert dict(first.counts) == {"no_caption": 1, "fetch_failed": 1, "unreadable": 1}
    assert [row["text"] for row in _replay(archive, tmp_path / "out")] == [
        "Photo sent in Example Fam."
    ]

    seen.clear()
    images["AT_2"] = picture()
    second = _capture(
        archive, messages, _bluebubbles(images, seen), captioner=ollama(["One.", "Two."], [])
    )
    assert dict(second.counts) == {"captioned": 2, "done": 1}
    assert seen == ["AT_1", "AT_2"]
    texts = sorted(row["text"] for row in _replay(archive, tmp_path / "out"))
    assert [text[-4:] for text in texts] == ["One.", "Two."]

    seen.clear()
    third = _capture(archive, messages, _bluebubbles(images, seen), captioner=ollama([], []))
    assert dict(third.counts) == {"done": 3} and seen == []


def test_a_dead_vision_server_is_asked_twice_at_most(tmp_path: Path, archive: RecallPaths) -> None:
    guids = [f"AT_{n}" for n in range(5)]
    asked: list[dict[str, Any]] = []
    result = _capture(
        archive,
        _messages(tmp_path / "messages", guids),
        _bluebubbles(dict.fromkeys(guids, picture()), []),
        captioner=ollama([500] * 5, asked),
    )
    assert len(asked) == 2 and result.caption_error == "HTTP 500"
    assert result.counts["no_caption"] == 5


@pytest.mark.parametrize("limits", [{"max_images": 0}, {"max_seconds": float("nan")}])
def test_invalid_limits_never_open_an_attachment(tmp_path, archive, limits):
    messages = _messages(tmp_path / "messages", ["AT_1"])
    with pytest.raises(ValueError, match="positive"):
        _capture(archive, messages, _bluebubbles({}, []), **limits)


def test_limits_stickers_and_connection_errors(tmp_path: Path, archive: RecallPaths) -> None:
    gifs = _messages(tmp_path / "gifs", ["AT_1"], mime="image/gif")
    seen: list[str] = []
    _capture(archive, gifs, _bluebubbles({}, seen), captioner=ollama([], []))
    assert seen == []

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    messages = _messages(tmp_path / "messages", ["AT_1", "AT_2"])
    down = _capture(archive, messages, httpx.Client(transport=httpx.MockTransport(refuse)))
    assert dict(down.counts) == {"fetch_failed": 2}
    limited = _capture(
        archive,
        messages,
        _bluebubbles({"AT_1": picture(), "AT_2": picture()}, seen),
        captioner=ollama(["One."], []),
        max_images=1,
    )
    assert limited.truncated == "max_images" and seen == ["AT_1"]


def test_a_library_photo_gains_its_named_people(tmp_path: Path, archive: RecallPaths) -> None:
    data = picture()
    checksum = base64.b64encode(hashlib.sha1(data).digest()).decode()
    fake = FakeImmich("4.0.0")
    asset = {
        "id": "11111111-1111-4111-8111-111111111111",
        "ownerId": OWNER,
        "checksum": checksum,
        "people": [
            {"id": AVERY, "name": "Avery Example", "isHidden": False},
            {"id": "x", "name": "Hidden Person", "isHidden": True},
        ],
    }
    searches: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/metadata"):
            searches.append(json.loads(request.content))
            return httpx.Response(200, json={"assets": {"items": [asset], "nextCursor": None}})
        return fake.handle(request)

    immich = ImmichClient(
        "https://photos.example.test",
        "k",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    _capture(
        archive,
        _messages(tmp_path / "messages", ["AT_1"]),
        _bluebubbles({"AT_1": data}, []),
        captioner=ollama(["A lake."], []),
        immich=immich,
    )
    assert searches[0]["filter"]["checksum"] == {"eq": checksum}
    (event,) = _replay(archive, tmp_path / "out")
    assert "People recognized by the author's library: Avery Example." in event["text"]
    assert "Hidden" not in json.dumps(event)


def test_captions_leave_out_what_a_photo_lacks() -> None:
    lines = "Two adults by a lake. There are no readable signs. No people are visible."
    made = ollama([f"{lines} No dogs allowed.", "There is no text."], [])
    image = Image.new("RGB", (8, 8))
    assert made.caption(image)["text"] == "Two adults by a lake. No dogs allowed."
    # Nothing else to say is still an answer, not a failing server.
    assert made.caption(image)["text"] == "There is no text."


@pytest.mark.parametrize("answer", [None, [], {"error": "no answer"}])
def test_malformed_caption_does_not_become_a_saved_description(answer):
    captioner = ollama([answer], [])
    assert captioner.caption(Image.new("RGB", (8, 8))) is None
    assert captioner.error


def test_evenly_and_shrink() -> None:
    assert evenly(list(range(10)), 3) == [1, 5, 8]
    assert evenly([1, 2], 5) == [1, 2] and evenly([1], 0) == []
    small = Image.open(io.BytesIO(shrink(Image.new("RGBA", (4000, 3000)))))
    assert small.size == (1280, 960) and small.mode == "RGB"


def test_place_name_reports_the_city_not_the_neighbourhood(tmp_path: Path) -> None:
    def row(name: str, lat: float, lon: float, code: str, district: str, people: int) -> str:
        fields = ["1", name, name, "", str(lat), str(lon), "P", code, "CA", "", "01", district]
        return "\t".join([*fields, "", "", str(people), "", "", "", ""])

    (tmp_path / "cities500.txt").write_text(
        "\n".join(
            [
                row("Bigton", 51.05, -114.08, "PPLA", "0600", 1_000_000),
                row("South Bigton", 50.90, -113.95, "PPLX", "0600", 20_000),
                row("Nexttown", 50.95, -113.90, "PPL", "0601", 15_000),
                row("Farport", 20.89, -156.47, "PPL", "0700", 26_000),
                row("Beachton", 20.765, -156.446, "PPL", "0700", 20_000),
                row("Beachton Heights", 20.743, -156.44, "PPLX", "0700", 4_000),
            ]
        )
    )
    (tmp_path / "admin1CodesASCII.txt").write_text("CA.01\tAlberta\tAlberta\t1\n")
    country = {"properties": {"ISO_A2_EH": "CA", "NAME_LONG": "Canada"}}
    (tmp_path / "ne_10m_admin_0_countries.geojson").write_text(json.dumps({"features": [country]}))
    where = str(tmp_path)
    assert place_name(50.901, -113.951, where) == "Bigton, Alberta, Canada"
    assert place_name(50.95, -113.901, where) == "Nexttown, Alberta, Canada"
    # The town next door, not the slightly larger one across the island.
    assert place_name(20.742, -156.441, where) == "Beachton, Alberta, Canada"
    assert place_name(30.0, -150.0, where) is None
    assert place_name(0, 0, where) is None and place_name(51.05, -114.08) is None


def _library_of(assets: list[dict[str, Any]], searches: list[dict[str, Any]]) -> ImmichClient:
    """A library that answers a checksum or a time search as Immich 4 does."""
    fake = FakeImmich("4.0.0")

    def handle(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/metadata"):
            return fake.handle(request)
        wanted = json.loads(request.content)["filter"]
        searches.append(wanted)
        if "checksum" in wanted:
            items = [a for a in assets if a["checksum"] == wanted["checksum"]["eq"]]
        else:
            between = wanted["takenAt"]
            items = [a for a in assets if between["gte"] <= a["fileCreatedAt"] < between["lt"]]
        return httpx.Response(200, json={"assets": {"items": items, "nextCursor": None}})

    return ImmichClient(
        "https://photos.example.test",
        "k",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )


def _original(size: int, **changes: Any) -> dict[str, Any]:
    """The library's own copy of `_gps_jpeg`, whose bytes are no longer the message's."""
    exif = {"model": "iPhone 13", "fileSizeInByte": size}
    exif |= {"exifImageWidth": 80, "exifImageHeight": 60} | changes.pop("exif", {})
    return {
        "id": "11111111-1111-4111-8111-111111111111",
        "ownerId": OWNER,
        "type": "IMAGE",
        "checksum": "another",
        "fileCreatedAt": "2026-12-11T19:24:00.512Z",
        "localDateTime": "2026-12-11T09:24:00.512Z",
        "exifInfo": exif,
        "people": [{"id": AVERY, "name": "Avery Example", "isHidden": False}],
        **changes,
    }


OTHER = "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize(
    ("assets", "named"),
    [
        (lambda n: [_original(n)], True),
        # Saved again: other bytes, the same pixels.
        (lambda n: [_original(n + 9, exif={"exifImageWidth": 60, "exifImageHeight": 80})], True),
        # Two in one second, and only one has its size.
        (lambda n: [_original(n), _original(n + 9, id=OTHER, people=[])], True),
        (lambda n: [_original(n), _original(n, id=OTHER)], False),
        (lambda n: [_original(n + 9), _original(n + 8, id=OTHER)], False),
        (lambda n: [_original(n + 9, exif={"exifImageWidth": 81})], False),
        (lambda n: [_original(n, exif={"model": "Pixel 9"})], False),
        (lambda n: [_original(n, localDateTime="2026-12-11T09:24:01.000Z")], False),
        (lambda n: [_original(n, ownerId="someone-else")], False),
        (lambda n: [_original(n, isTrashed=True)], False),
    ],
)
def test_a_copy_without_its_location_is_known_by_when_and_with_what_it_was_taken(
    tmp_path: Path, archive: RecallPaths, assets: Any, named: bool
) -> None:
    data = _gps_jpeg()
    searches: list[dict[str, Any]] = []
    _capture(
        archive,
        _messages(tmp_path / "messages", ["AT_1"]),
        _bluebubbles({"AT_1": data}, []),
        captioner=ollama(["A lake."], []),
        immich=_library_of(assets(len(data)), searches),
    )
    assert searches[1]["takenAt"] == {
        "gte": "2026-12-11T19:24:00.000Z",
        "lt": "2026-12-11T19:24:01.000Z",
    }
    (event,) = _replay(archive, tmp_path / "out")
    assert ("Avery Example" in event["text"]) is named


def test_a_photo_is_looked_up_again_until_it_has_names(
    tmp_path: Path, archive: RecallPaths
) -> None:
    data, seen = _gps_jpeg(), []
    messages = _messages(tmp_path / "messages", ["AT_1"])

    def run(assets: list[dict[str, Any]], searches: list[dict[str, Any]]) -> dict[str, int]:
        client = _bluebubbles({"AT_1": data}, seen)
        captions = ollama(["A lake."], [])
        library = _library_of(assets, searches)
        return dict(_capture(archive, messages, client, captioner=captions, immich=library).counts)

    assert run([], []) == {"captioned": 1}
    assert run([], []) == {"done": 1}
    # Uploaded since, but nobody is named in it yet.
    assert run([_original(len(data), people=[])], []) == {"done": 1, "found_in_library": 1}
    assert run([_original(len(data), people=[])], []) == {"done": 1}
    assert run([_original(len(data))], []) == {"done": 1, "found_in_library": 1}
    searches: list[dict[str, Any]] = []
    assert run([_original(len(data))], searches) == {"done": 1} and searches == []
    assert seen == ["AT_1"]
    (event,) = _replay(archive, tmp_path / "out")
    assert "Avery Example" in event["text"] and "A lake." in event["text"]


def _telegram(root: Path, ids: list[int]) -> RecallPaths:
    paths = RecallPaths.from_root(root)
    paths.ensure_directories()
    events = [
        {
            "event_id": f"evt_t{i}",
            "source": "telegram",
            "account": "personal",
            "timestamp": "2026-12-11T19:25:23Z",
            "conversation_id": "-100",
            "conversation_label": "Example Family",
            "sender_identity_id": "ident_sender",
            "tags": ["message", "telegram", "group", "photo"],
        }
        for i in ids
    ]
    artifacts = [
        {
            "artifact_id": f"artifact_t{i}",
            "event_ids": [f"evt_t{i}"],
            "kind": "photo",
            "mime_type": None,
            "source_object_id": str(i),
            "raw_ref": {"locator": {"message_id": i}},
        }
        for i in ids
    ]
    write_jsonl(paths.normalized_event_path(DAY), events)
    write_jsonl(paths.artifact_metadata_path("telegram", DAY), artifacts)
    return paths


def test_a_telegram_photo_is_deleted_only_once_it_is_described(
    tmp_path: Path, archive: RecallPaths
) -> None:
    spool = telegram_spool(archive)
    spool.mkdir(parents=True)
    held, bad, old = (spooled_photo(spool, -100, i) for i in (1, 2, 9))
    held.write_bytes(picture())
    bad.write_bytes(b"not a photo")
    old.write_bytes(picture())
    os.utime(old, (0, 0))
    messages = _messages(tmp_path / "messages", [])
    telegram = _telegram(tmp_path / "telegram", [1, 2, 3])

    def run(answers: list[Any]) -> dict[str, int]:
        client = _bluebubbles({}, [])
        captioner = ollama(answers, [])
        result = _capture(archive, messages, client, captioner=captioner, telegram=telegram)
        return dict(result.counts)

    assert run([None]) == {"no_caption": 1, "unreadable": 1}
    assert held.exists() and not bad.exists() and not old.exists()
    assert run(["Two children on a sled."]) == {"captioned": 1, "done": 1}
    assert list(spool.iterdir()) == []
    assert run([]) == {"done": 2}
    (event,) = _replay(archive, tmp_path / "out")
    assert event["raw_fragment"]["parent_event_id"] == "evt_t1"
    assert event["text"] == (
        "Photo sent in Example Family. Shows (described by a local model): Two children on a sled."
    )
