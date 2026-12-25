"""Immich library metadata: v3.0/3.1, v3.2+ and v4 servers faked from their OpenAPI specs."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from PIL import Image

import recall.normalize.rebuild as replay
from recall.connectors.immich.capture import capture_immich
from recall.connectors.immich.client import ROUTES, ImmichClient, ImmichError
from recall.connectors.immich.normalize import sync_immich_entities
from recall.photos.caption import Captioner
from recall.search import build_index, search
from recall.storage.jsonl import read_jsonl, write_jsonl
from recall.storage.paths import RecallPaths

ORIGIN = "https://photos.example.test"
OWNER = "00000000-0000-4000-8000-000000000001"
PARTNER = "00000000-0000-4000-8000-000000000002"
AVERY = "33333333-3333-4333-8333-333333333333"
UNNAMED = "44444444-4444-4444-8444-444444444444"
HIDDEN = "66666666-6666-4666-8666-666666666666"
TZ = "America/Edmonton"
READ_ONLY = ["asset.read", "asset.view", "user.read"]
# Values that must never reach raw or normalized output.
FORBIDDEN = (
    "51.0447",
    "-114.0719",
    "thumbhashvalue",
    "/usr/src/app/upload",
    "owner@example.test",
    "1990-01-02",
    "/thumbs/",
    "Hidden Person",
    "latitude",
    "longitude",
    "thumbhash",
    "originalPath",
    "birthDate",
    "thumbnailPath",
    "lensModel",
)


def _asset(asset_id: str, *, empty: Any, **overrides: Any) -> dict[str, Any]:
    asset = {
        "id": asset_id,
        "ownerId": OWNER,
        "owner": {"id": OWNER, "email": "owner@example.test", "name": "Owner"},
        "type": "IMAGE",
        "originalMimeType": "image/heic",
        "originalFileName": "IMG_0042.HEIC",
        "originalPath": "/usr/src/app/upload/library/IMG_0042.HEIC",
        "checksum": "c2FtcGxlLXNoYTEtbm90LXJlYWw=",
        "thumbhash": "thumbhashvalue",
        # 11:02 wall time in Hawaii.
        "fileCreatedAt": "2026-12-11T21:02:11.000Z",
        "localDateTime": "2026-12-11T11:02:11.000Z",
        "createdAt": "2026-12-11T21:40:03.000Z",
        "updatedAt": "2026-12-11T21:41:10.000Z",
        "visibility": "timeline",
        "isTrashed": False,
        "isFavorite": True,
        "isArchived": False,
        "duration": None,
        "width": 4032,
        "height": 3024,
        "livePhotoVideoId": None,
        "stack": None,
        "tags": [{"id": "t1", "name": "Example", "value": "Trips/Example"}],
        "exifInfo": {
            "dateTimeOriginal": "2026-12-11T21:02:11.000Z",
            "timeZone": "Pacific/Honolulu",
            "city": "Exampleton",
            "state": "Hawaii",
            "country": "United States of America",
            "latitude": 51.0447,
            "longitude": -114.0719,
            "make": "Apple",
            "model": "iPhone 17",
            "lensModel": "iPhone 17 back camera",
            "description": "Sunset at the beach",
            "rating": None,
        },
        "people": [
            {
                "id": AVERY,
                "name": "Avery Example",
                "isHidden": False,
                "birthDate": "1990-01-02",
                "thumbnailPath": "/thumbs/a.jpeg",
            },
            {
                "id": UNNAMED,
                "name": empty,
                "isHidden": False,
                "birthDate": None,
                "thumbnailPath": empty,
            },
            {
                "id": HIDDEN,
                "name": "Hidden Person",
                "isHidden": True,
                "birthDate": None,
                "thumbnailPath": "/thumbs/h.jpeg",
            },
        ],
    }
    asset.update(overrides)
    return asset


def _assets(empty: Any) -> list[list[dict[str, Any]]]:
    video_exif = {
        "city": empty,
        "state": empty,
        "country": empty,
        "make": empty,
        "model": empty,
        "description": empty,
        "timeZone": empty,
        "latitude": None,
        "longitude": None,
    }
    return [
        [
            _asset("11111111-1111-4111-8111-111111111111", empty=empty),
            _asset(
                "22222222-2222-4222-8222-222222222222",
                empty=empty,
                type="VIDEO",
                originalFileName="IMG_0043.MOV",
                duration=83_000,
                isFavorite=False,
                fileCreatedAt="2026-12-12T02:30:00.000Z",
                localDateTime="2026-12-11T19:30:00.000Z",
                exifInfo=video_exif,
                people=[],
                tags=[],
            ),
            _asset("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3", empty=empty, ownerId=PARTNER),
        ],
        [
            _asset(
                "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4",
                empty=empty,
                visibility="archive",
                originalFileName="recall-scan-x.jpg",
            ),
            _asset("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5", empty=empty, isTrashed=True),
            _asset(
                "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa6",
                empty=empty,
                fileCreatedAt="2026-12-10T05:00:00.000Z",
            ),
            _asset("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa7", empty=empty, type="AUDIO"),
            _asset("11111111-1111-4111-8111-111111111111", empty=empty),
        ],
    ]


def picture() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), "teal").save(buffer, "JPEG")
    return buffer.getvalue()


class FakeImmich:
    """Answers like an Immich server of one version; records every request."""

    def __init__(
        self, version: str, *, permissions: list[str] | None = None, fail_page: int | None = None
    ) -> None:
        major, minor, patch = (int(part) for part in version.split("."))
        self.version = {"major": major, "minor": minor, "patch": patch, "prerelease": None}
        if major >= 4:
            self.version["featureLevel"] = 3
        self.v4 = major >= 4
        self.cursor = (major, minor) >= (3, 2)
        self.empty = None if self.v4 else ""
        self.pages = _assets(self.empty)
        self.permissions = READ_ONLY if permissions is None else permissions
        self.fail_page = fail_page
        self.requests: list[httpx.Request] = []
        self.preview = picture()

    def client(self) -> ImmichClient:
        return ImmichClient(
            ORIGIN, "secret-key", client=httpx.Client(transport=httpx.MockTransport(self.handle))
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/server/version":
            return httpx.Response(200, json=self.version)
        if path == "/api/api-keys/me":
            return httpx.Response(
                200,
                json={
                    "id": "k",
                    "name": "recall",
                    "createdAt": "x",
                    "updatedAt": "x",
                    "permissions": self.permissions,
                },
            )
        if path == "/api/users/me":
            return httpx.Response(200, json={"id": OWNER, "email": "owner@example.test"})
        if path.endswith("/thumbnail"):
            assert dict(request.url.params) == {"size": "preview"}
            return httpx.Response(200, content=self.preview)
        if path == "/api/search/metadata":
            body = json.loads(request.content)
            token = body.get("cursor" if self.cursor else "page")
            index = 0 if token is None else (1 if token in ("c2", 2) else 99)
            if index == self.fail_page:
                return httpx.Response(500, json={"message": "boom"})
            items = self.pages[index]
            last = index == len(self.pages) - 1
            assets: dict[str, Any] = {"count": len(items), "items": items, "facets": []}
            if self.cursor:
                assets["nextCursor"] = None if last else "c2"
                assets["nextPage"] = None
            else:
                assets["nextPage"] = None if last else "2"
            if not self.v4:
                # Misleading on purpose: paging must not stop on total.
                assets["total"] = 1
            return httpx.Response(200, json={"assets": assets, "albums": {"items": []}})
        return httpx.Response(404, json={"message": "not faked"})


def _capture(root: Path, fake: FakeImmich, **options: Any):
    paths = RecallPaths.from_root(root)
    paths.ensure_directories()
    with fake.client() as client:
        result = capture_immich(
            paths,
            client,
            first="2026-12-11",
            last="2026-12-11",
            timezone_name=TZ,
            now=lambda: datetime(2026, 12, 13, 12, tzinfo=UTC),
            **options,
        )
    return paths, result


@pytest.mark.parametrize("version", ["3.1.0", "3.4.2", "4.0.0"])
def test_capture_pages_each_version_and_keeps_only_allowlisted_fields(
    tmp_path: Path, version: str
) -> None:
    fake = FakeImmich(version)
    paths, result = _capture(tmp_path, fake)

    assert result.paging == ("page" if version == "3.1.0" else "cursor")
    assert result.pages == 2 and result.fetched == 8
    assert result.captured == 2
    assert dict(result.skipped) == {
        "other_owner": 1,
        "not_timeline": 1,
        "trashed": 1,
        "outside_window": 1,
        "type": 1,
        "repeat": 1,
    }
    searches = [json.loads(r.content) for r in fake.requests if r.url.path.endswith("/metadata")]
    if version == "3.1.0":
        assert "filter" not in searches[0] and searches[0]["visibility"] == "timeline"
        assert "page" not in searches[0] and searches[1]["page"] == 2
    else:
        assert searches[0]["filter"]["visibility"] == {"eq": "timeline"}
        # Older zone databases disagree about Edmonton's winter offset.
        bounds = searches[0]["filter"]["takenAt"]
        assert datetime.fromisoformat(bounds["gte"]) == datetime(2026, 12, 11, tzinfo=ZoneInfo(TZ))
        assert datetime.fromisoformat(bounds["lt"]) == datetime(2026, 12, 12, tzinfo=ZoneInfo(TZ))
        assert "cursor" not in searches[0] and searches[1]["cursor"] == "c2"
        assert all("page" not in body for body in searches)
    for request in fake.requests:
        assert request.headers["content-type"] == "application/json"
        assert request.headers["x-api-key"] == "secret-key"
        assert not any(
            word in request.url.path
            for word in ("original", "thumbnail", "video", "download", "playback")
        )

    raw = result.path.read_text()
    for value in (*FORBIDDEN, "secret-key"):
        assert value not in raw, value
    photo, video = read_jsonl(result.path)
    assert set(photo) == {
        "source",
        "account",
        "capture_mode",
        "received_at",
        "server",
        "asset",
        "exif",
        "people",
        "place",
        "caption",
    }
    assert photo["server"] == {
        "url": ORIGIN,
        "host": "photos.example.test",
        "version": version,
        "owner_id": OWNER,
    }
    assert photo["exif"]["city"] == "Exampleton" and photo["exif"]["rating"] is None
    assert [p["name"] for p in photo["people"]] == ["Avery Example", None, None]
    # No place list here, so the city Immich recorded stands.
    assert photo["place"] == "Exampleton, Hawaii, United States of America"
    assert photo["caption"] is None and video["place"] is None
    # "" (v3) and null (v4) both arrive as null.
    assert video["exif"]["city"] is None and video["exif"]["model"] is None
    assert video["asset"]["duration"] == 83_000


def test_a_key_missing_a_permission_is_refused_before_searching(tmp_path: Path) -> None:
    fake = FakeImmich("4.0.0", permissions=["asset.read", "asset.view", "asset.delete"])
    with pytest.raises(ImmichError, match="lacks: user.read"):
        _capture(tmp_path, fake)
    assert not any(r.url.path.endswith("/metadata") for r in fake.requests)
    assert not (tmp_path / "data/raw/immich").exists()


@pytest.mark.parametrize("extra", [["all"], [*READ_ONLY, "asset.upload", "asset.delete"]])
def test_a_shared_key_that_can_write_is_only_ever_used_to_read(
    tmp_path: Path, extra: list[str]
) -> None:
    fake = FakeImmich("4.0.0", permissions=extra)
    _, result = _capture(tmp_path, fake, captioner=ollama(["A beach."], []))
    assert result.captured == 2
    assert {(r.method, r.url.path.rsplit("/", 1)[-1]) for r in fake.requests} == {
        ("GET", "version"),
        ("GET", "me"),
        ("POST", "metadata"),
        ("GET", "thumbnail"),
    }


@pytest.mark.parametrize("version", ["2.9.0", "5.0.0"])
def test_refuses_unknown_major_versions(tmp_path: Path, version: str) -> None:
    fake = FakeImmich(version)
    with pytest.raises(ImmichError, match="Unsupported"):
        _capture(tmp_path, fake)
    assert [r.url.path for r in fake.requests] == ["/api/server/version"]


def test_origin_cannot_put_login_details_in_saved_photo_links() -> None:
    with pytest.raises(ImmichError, match="IMMICH_URL") as error:
        ImmichClient("https://user:private@photos.example.test", "key")
    assert "private" not in str(error.value)


def test_client_refuses_media_and_write_routes_without_sending() -> None:
    sent: list[httpx.Request] = []
    client = ImmichClient(
        ORIGIN,
        "k",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
        ),
    )
    for method, path in [
        ("GET", "/assets/x/original"),
        ("GET", "/assets/x/thumbnail"),
        ("GET", "/assets/x/video/playback"),
        ("POST", "/assets"),
        ("DELETE", "/assets"),
        ("POST", "/download/archive"),
        ("GET", "/assets/x"),
        ("GET", "/albums"),
        ("GET", "/albums/x"),
    ]:
        with pytest.raises(ImmichError, match="Refusing"):
            client._call(method, path)
    assert sent == []
    assert {method for method, _ in ROUTES} == {"GET", "POST"}


def test_oversized_preview_stops_reading_at_the_limit(monkeypatch) -> None:
    monkeypatch.setattr("recall.connectors.immich.client.MAX_PREVIEW_BYTES", 4)

    def chunks():
        yield b"1234"
        yield b"5"
        pytest.fail("Read beyond the size limit")

    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=chunks()))
    with httpx.Client(transport=transport) as http:
        with pytest.raises(ImmichError, match="too large"):
            ImmichClient(ORIGIN, "key", client=http).preview(AVERY)


def test_failed_page_writes_nothing(tmp_path: Path) -> None:
    fake = FakeImmich("4.0.0", fail_page=1)
    with pytest.raises(ImmichError, match="HTTP 500"):
        _capture(tmp_path, fake)
    assert not (tmp_path / "data/raw/immich").exists()


def test_limits_stop_capture_and_say_so(tmp_path: Path) -> None:
    _, result = _capture(tmp_path / "a", FakeImmich("4.0.0"), max_assets=1)
    assert (result.truncated, result.fetched, result.captured) == ("max_assets", 1, 1)

    # A page beyond the configured limit must not be requested, even at an exact boundary.
    fake = FakeImmich("4.0.0", fail_page=1)
    _, result = _capture(tmp_path / "boundary", fake, max_assets=len(fake.pages[0]))
    assert result.truncated == "max_assets" and result.pages == 1

    ticks = iter([0.0] + [100.0] * 50)
    _, result = _capture(
        tmp_path / "b", FakeImmich("4.0.0"), max_seconds=50, clock=lambda: next(ticks)
    )
    assert result.truncated == "max_seconds" and result.captured == 0
    with pytest.raises(ValueError):
        _capture(tmp_path / "c", FakeImmich("4.0.0"), max_assets=0)


def test_capture_deadline_also_stops_previews(tmp_path):
    fake = FakeImmich("4.0.0")
    ticks = iter([0.0, 0.0] + [100.0] * 10)
    _, result = _capture(
        tmp_path, fake, max_seconds=50, clock=lambda: next(ticks), captioner=ollama([], [])
    )
    assert result.truncated == "max_seconds" and result.captured == 1
    assert not any(r.url.path.endswith("/thumbnail") for r in fake.requests)


@pytest.mark.parametrize("version", ["3.1.0", "4.0.0"])
def test_replay_makes_one_event_per_asset_with_unlinked_people(
    tmp_path: Path, version: str
) -> None:
    inputs, result = _capture(tmp_path / "in", FakeImmich(version))
    output = RecallPaths.from_root(tmp_path / "out")
    jobs = replay.rebuild_range(
        inputs, output, first="2026-12-11", last="2026-12-11", sources=["immich"], timezone_name=TZ
    )
    assert [job["status"] for job in jobs] == ["success"]
    events = read_jsonl(output.normalized_event_path("2026-12-11"))
    photo, video = sorted(events, key=lambda row: row["timestamp"])
    assert photo["kind"] == "photo" and video["kind"] == "video"
    assert photo["text"] == (
        "Photo taken 11:02 local time in Exampleton, Hawaii, United States of America "
        "(Apple iPhone 17), favorite. People: Avery Example, plus 2 unnamed people. "
        "Tags: Trips/Example. Description: Sunset at the beach"
    )
    # Taken 19:30 local, 2026-12-12 02:30 UTC: still 2026-12-11 in Edmonton.
    assert video["text"] == "Video (1:23) taken 19:30 local time."
    assert photo["source_urls"] == [f"{ORIGIN}/photos/11111111-1111-4111-8111-111111111111"]
    assert photo["raw_ref"]["path"] == str(result.path)
    assert photo["raw_ref"]["locator"]["asset_id"] == "11111111-1111-4111-8111-111111111111"
    assert photo["raw_fragment"]["place"] == "Exampleton, Hawaii, United States of America"
    assert len(photo["participant_identity_ids"]) == 1
    assert photo["participant_person_ids"] == [] and photo["sender_person_id"] is None
    text = json.dumps(events)
    for value in (*FORBIDDEN, "None", " in ,"):
        assert value not in text, value

    sync_immich_entities(inputs, date=result.path.parent.name)
    with sqlite3.connect(inputs.database) as db:
        rows = db.execute("SELECT kind, value, person_id FROM identities ORDER BY kind").fetchall()
        aliases = db.execute("SELECT value FROM identity_aliases").fetchall()
    assert rows == [("immich_person", AVERY, None), ("immich_user", OWNER, None)]
    assert aliases == [("Avery Example",)]

    index = Path(build_index([output])["index"])
    hits = search(index, "Exampleton Avery")
    assert [hit["event"]["event_id"] for hit in hits] == [photo["event_id"]]
    assert search(index, "sunset", sources=["immich"])


def test_missing_camera_does_not_imply_a_screenshot(tmp_path):
    fake = FakeImmich("4.0.0")
    fake.pages[0][0]["exifInfo"] = {}
    inputs, _ = _capture(tmp_path / "in", fake)
    output = RecallPaths.from_root(tmp_path / "out")
    replay.rebuild_range(
        inputs, output, first="2026-12-11", last="2026-12-11", sources=["immich"], timezone_name=TZ
    )
    photo = next(
        row
        for row in read_jsonl(output.normalized_event_path("2026-12-11"))
        if row["kind"] == "photo"
    )
    assert photo["text"].startswith("Image dated 11:02 local time")


def test_backup_folder_is_not_evidence_of_an_empty_day(tmp_path: Path) -> None:
    inputs, result = _capture(tmp_path / "in", FakeImmich("4.0.0"))
    output = RecallPaths.from_root(tmp_path / "out")
    day = "2026-12-11"

    def rebuild():
        return replay.rebuild_range(
            inputs, output, first=day, last=day, sources=["immich"], timezone_name=TZ
        )[0]["status"]

    assert rebuild() == "success"
    saved = output.normalized_event_path(day).read_bytes()
    result.path.parent.rename(inputs.raw / "immich" / "backup")
    assert rebuild() == "missing"
    assert output.normalized_event_path(day).read_bytes() == saved


def test_latest_observation_moves_an_asset_to_its_new_day(tmp_path: Path) -> None:
    inputs, result = _capture(tmp_path / "in", FakeImmich("4.0.0"))
    output = RecallPaths.from_root(tmp_path / "out")
    replay.rebuild_range(
        inputs, output, first="2026-12-11", last="2026-12-12", sources=["immich"], timezone_name=TZ
    )
    assert len(read_jsonl(output.normalized_event_path("2026-12-11"))) == 2
    first = read_jsonl(result.path)[0]
    later = json.loads(json.dumps(first))
    later["asset"]["fileCreatedAt"] = "2026-12-12T18:00:00Z"
    later["received_at"] = "2026-12-20T12:00:00Z"
    write_jsonl(inputs.raw_capture_dir("immich", "2026-12-20") / "assets.jsonl", [later])
    trashed = json.loads(json.dumps(read_jsonl(result.path)[1]))
    trashed["asset"]["isTrashed"] = True
    write_jsonl(inputs.raw_capture_dir("immich", "2026-12-21") / "assets.jsonl", [trashed])

    replay.rebuild_range(
        inputs, output, first="2026-12-11", last="2026-12-12", sources=["immich"], timezone_name=TZ
    )
    assert read_jsonl(output.normalized_event_path("2026-12-11")) == []
    moved = read_jsonl(output.normalized_event_path("2026-12-12"))
    assert [row["raw_ref"]["path"] for row in moved] == [
        str(inputs.raw_capture_dir("immich", "2026-12-20") / "assets.jsonl")
    ]

    # Repeating the same observation changes nothing.
    write_jsonl(
        inputs.raw_capture_dir("immich", "2026-12-20") / "assets.jsonl", [later], append=True
    )
    replay.rebuild_range(
        inputs, output, first="2026-12-11", last="2026-12-12", sources=["immich"], timezone_name=TZ
    )
    assert len(read_jsonl(output.normalized_event_path("2026-12-12"))) == 1


def test_capture_command_reads_root_env_and_never_prints_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import recall.connectors.immich.cli as cli
    from recall.cli.main import app

    monkeypatch.delenv("IMMICH_URL", raising=False)
    monkeypatch.delenv("IMMICH_API_KEY", raising=False)
    fake = FakeImmich("3.4.2")
    made: list[tuple[str, str]] = []

    def client(url: str, key: str) -> ImmichClient:
        made.append((url, key))
        return fake.client()

    monkeypatch.setattr(cli, "ImmichClient", client)
    root = tmp_path / "archive"
    root.mkdir()
    runner = CliRunner()
    missing = runner.invoke(
        app,
        ["capture", "immich", "--root", str(root), "--from", "2026-12-11", "--to", "2026-12-11"],
    )
    assert missing.exit_code == 1 and made == []
    (root / ".env").write_text(f"IMMICH_URL={ORIGIN}\nIMMICH_API_KEY=secret-key\n")
    result = runner.invoke(
        app,
        ["capture", "immich", "--root", str(root), "--from", "2026-12-11", "--to", "2026-12-11"],
    )
    assert result.exit_code == 0, result.output
    assert made == [(ORIGIN, "secret-key")]
    assert "captured=2" in result.output and "truncated=-" in result.output
    assert "secret-key" not in result.output
    with sqlite3.connect(RecallPaths.from_root(root).database) as db:
        assert db.execute("SELECT count(*) FROM identities").fetchone() == (2,)


def ollama(answers: list[Any], seen: list[dict[str, Any]]) -> Captioner:
    """A fake vision server: a number answers with that HTTP status."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        answer = answers.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json={"response": answer})

    return Captioner(
        "http://vision.test:11434", client=httpx.Client(transport=httpx.MockTransport(handle))
    )


def test_captions_are_kept_and_unchanged_assets_are_not_saved_again(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    root = tmp_path / "in"
    _, down = _capture(root, FakeImmich("4.0.0"), captioner=ollama([500], seen))
    assert (down.captured, down.captioned, down.caption_error) == (2, 0, "HTTP 500")

    fake = FakeImmich("4.0.0")
    _, made = _capture(root, fake, captioner=ollama([" A  beach\nat sunset. "], seen))
    assert (made.captured, made.unchanged, made.captioned) == (1, 1, 1)
    # Only the photo is fetched, never the video.
    previews = [r.url.path for r in fake.requests if r.url.path.endswith("/thumbnail")]
    assert previews == ["/api/assets/11111111-1111-4111-8111-111111111111/thumbnail"]

    again = FakeImmich("4.0.0")
    paths, same = _capture(root, again, captioner=ollama([], seen))
    assert (same.captured, same.unchanged, same.captioned) == (0, 2, 0)
    assert not any(r.url.path.endswith("/thumbnail") for r in again.requests)

    output = RecallPaths.from_root(tmp_path / "out")
    replay.rebuild_range(
        paths, output, first="2026-12-11", last="2026-12-11", sources=["immich"], timezone_name=TZ
    )
    photo = read_jsonl(output.normalized_event_path("2026-12-11"))[0]
    assert photo["text"].endswith("Shows (described by a local model): A beach at sunset.")
    assert photo["raw_fragment"]["captioned"] is True


def test_capture_does_not_reuse_other_library_records(tmp_path):
    _, initial = _capture(tmp_path, FakeImmich("4.0.0"), captioner=ollama(["First."], []))
    rows = read_jsonl(initial.path)
    for row in rows:
        row["server"]["host"] = "previous.example.test"
    write_jsonl(initial.path, rows)
    _, result = _capture(tmp_path, FakeImmich("4.0.0"))
    assert result.captured == 2
    assert read_jsonl(initial.path)[2]["caption"] is None


def test_coordinates_name_the_city_and_are_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "recall.connectors.immich.capture.place_name", lambda lat, lon: f"Near {lat:.0f} {lon:.0f}"
    )
    _, result = _capture(tmp_path, FakeImmich("4.0.0"))
    assert read_jsonl(result.path)[0]["place"] == "Near 51 -114"
    assert "51.0447" not in result.path.read_text()


def test_a_day_without_photos_is_captured_empty(tmp_path: Path) -> None:
    fake = FakeImmich("4.0.0")
    fake.pages = [[], []]
    inputs, result = _capture(tmp_path / "in", fake)
    day = result.path.parent.name
    output = RecallPaths.from_root(tmp_path / "out")
    jobs = replay.rebuild_range(
        inputs, output, first=day, last=day, sources=["immich"], timezone_name=TZ
    )
    assert [job["status"] for job in jobs] == ["captured-empty"]
