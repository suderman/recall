"""Names by faces, with a fake library and a fake face model. Faces are made-up vectors."""

from __future__ import annotations

import io
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from test_immich import OWNER, FakeImmich, ollama, picture
from test_message_photos import (  # noqa: F401
    _bluebubbles,
    _capture,
    _gps_jpeg,
    _library_of,
    _messages,
    _original,
    _replay,
    archive,
)
from typer.testing import CliRunner

from recall.cli.main import app
from recall.connectors.immich.client import ImmichClient
from recall.photos.faces import FaceModel, FaceNamer, build_index, index_path
from recall.storage.paths import RecallPaths

NOW = datetime(2026, 12, 30, tzinfo=UTC)
AVERY, BLAKE, HIDDEN, NOBODY = (
    f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in "3456"
)


def face(angle: float, turn: int = 0) -> list[float]:
    """A face ANGLE degrees from Avery's, in a direction of its own per TURN."""
    vector = [0.0] * 32
    vector[0], vector[1 + turn] = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return vector


class Library:
    """Photos of (asset, day, [(person, name, vector)]), and the model that sees them."""

    def __init__(self, photos: list[tuple[int, str, list[tuple[str, str, list[float]]]]]) -> None:
        self.photos = {f"{n:08d}-0000-4000-8000-000000000000": (day, who) for n, day, who in photos}
        self.measured: list[str] = []
        self.sent: list[bytes] = []
        self.answer: Any = None
        self.fake = FakeImmich("4.0.0", permissions=["asset.read", "asset.view", "user.read"])

    def immich(self) -> ImmichClient:
        return ImmichClient(
            "https://photos.example.test",
            "k",
            client=httpx.Client(transport=httpx.MockTransport(self._immich)),
        )

    def model(self) -> FaceModel:
        client = httpx.Client(transport=httpx.MockTransport(self._model))
        return FaceModel("http://faces.test:3003/", client=client)

    def _immich(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/search/metadata":
            assets = [
                {
                    "id": key,
                    "type": "IMAGE",
                    "ownerId": OWNER,
                    "fileCreatedAt": f"{day}T10:00:00.000Z",
                    "people": [
                        {"id": p, "name": name, "isHidden": p == HIDDEN} for p, name, _ in who
                    ],
                }
                for key, (day, who) in self.photos.items()
            ]
            return httpx.Response(200, json={"assets": {"items": assets, "nextCursor": None}})
        if path == "/api/faces":
            _, who = self.photos[request.url.params["id"]]
            boxes = [
                {
                    "person": {"id": person, "name": name},
                    "imageWidth": 2000,
                    "imageHeight": 1000,
                    "boundingBoxX1": 400 * i,
                    "boundingBoxY1": 100,
                    "boundingBoxX2": 400 * i + 200,
                    "boundingBoxY2": 300,
                }
                for i, (person, name, _) in enumerate(who)
            ]
            return httpx.Response(200, json=[*boxes, {"person": None}])
        if path.endswith("/thumbnail"):
            return httpx.Response(200, content=path.split("/")[-2].encode())
        return self.fake.handle(request)

    def _model(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/predict"
        if isinstance(self.answer, httpx.Response):
            return self.answer
        for key, (_, who) in self.photos.items():
            if key.encode() in request.content:
                self.measured.append(key)
                # And a face in the background that the library never saw.
                return httpx.Response(200, json=self._seen([*(v for *_, v in who), face(90, 12)]))
        self.sent.append(request.content)
        return httpx.Response(200, json=self._seen(self.answer or []))

    def _seen(self, vectors: list[list[float]]) -> dict[str, Any]:
        """As Immich's model answers: half the library's size, the numbers as text."""
        return {
            "imageWidth": 1000,
            "imageHeight": 500,
            "facial-recognition": [
                {
                    "boundingBox": {"x1": 200 * i, "y1": 52, "x2": 200 * i + 98, "y2": 150},
                    "embedding": json.dumps([7 * value for value in vector]),
                    "score": 0.9,
                }
                for i, vector in enumerate(vectors)
            ],
        }


def _family() -> Library:
    """Avery at 0 to 8 degrees, Blake 60 degrees away, each in five photos of one month apart."""
    photos = []
    for n in range(5):
        avery = (AVERY, "Avery Example", face(2.0 * n))
        others = [(NOBODY, "", face(90, 5)), (HIDDEN, "Hidden Person", face(90, 9))]
        photos.append((n, f"2026-0{n + 3}-10", [avery, *others]))
        photos.append((n + 10, f"2026-0{n + 3}-11", [(BLAKE, "Blake", face(60 + n))]))
    return Library(photos)


@pytest.fixture
def paths(tmp_path: Path) -> RecallPaths:
    paths = RecallPaths.from_root(tmp_path / "archive")
    paths.ensure_directories()
    return paths


def _find(paths: RecallPaths, library: Library, *vectors: list[float]) -> Any:
    library.answer = list(vectors)
    return FaceNamer(paths, library.model()).find(Image.new("RGB", (3000, 2000)))


def test_a_face_gets_a_name_only_when_several_agree_and_nobody_else_is_close(
    paths: RecallPaths,
) -> None:
    library = _family()
    counts = build_index(paths, library.immich(), library.model(), now=NOW)
    assert counts["people"] == 2 and counts["faces"] == 10
    assert _find(paths, library, face(5)) == {"people": ["Avery Example"], "unknown": 0}
    assert _find(paths, library, face(75)) == {"people": ["Blake"], "unknown": 0}
    # Halfway between the two, and like nobody at all.
    assert _find(paths, library, face(34)) == {"people": [], "unknown": 1}
    assert _find(paths, library, face(90, 20)) == {"people": [], "unknown": 1}
    # Those beside them whom nobody named, whom the author hid, or whom the library missed.
    beside = [face(90, 5), face(90, 9), face(90, 12)]
    assert _find(paths, library, *beside) == {"people": [], "unknown": 3}
    both = _find(paths, library, face(3), face(62), face(4), face(90, 20))
    assert both == {"people": ["Avery Example", "Blake"], "unknown": 2}
    assert _find(paths, library) == {"people": [], "unknown": 0}
    # The model gets a smaller picture without the original's metadata.
    assert b"Exif" not in library.sent[-1]


def test_two_known_faces_are_not_enough(paths: RecallPaths) -> None:
    library = _family()
    library.photos = dict(list(library.photos.items())[:4])
    build_index(paths, library.immich(), library.model(), now=NOW)
    assert _find(paths, library, face(1)) == {"people": [], "unknown": 1}


def test_the_index_is_private_follows_names_and_measures_a_photo_once(paths: RecallPaths) -> None:
    library = _family()
    assert build_index(paths, library.immich(), library.model(), now=NOW)["measured"] == 10
    path = index_path(paths)
    assert path.stat().st_mode & 0o777 == 0o600
    assert "Hidden" not in path.read_text() and NOBODY not in path.read_text()
    assert "measured" not in build_index(paths, library.immich(), library.model(), now=NOW)
    assert len(library.measured) == 10
    # Blake is called something else now, and one of the photos turned out to be of Avery.
    for key, (day, who) in list(library.photos.items()):
        renamed = [(p, "Robin" if p == BLAKE else name, v) for p, name, v in who]
        library.photos[key] = (day, renamed)
    first = next(key for key, (_, who) in library.photos.items() if who[0][0] == BLAKE)
    library.photos[first] = (library.photos[first][0], [(AVERY, "Avery Example", face(60))])
    assert build_index(paths, library.immich(), library.model(), now=NOW)["measured"] == 1
    assert _find(paths, library, face(75)) == {"people": [], "unknown": 1}
    assert "Robin" in path.read_text() and "Blake" not in path.read_text()
    # No longer named, no longer known.
    library.photos = {k: v for k, v in library.photos.items() if v[1][0][0] == AVERY}
    build_index(paths, library.immich(), library.model(), now=NOW)
    assert _find(paths, library, face(75)) == {"people": [], "unknown": 1}


def test_a_short_run_goes_on_the_next_time_and_a_busy_month_counts_as_two(
    paths: RecallPaths,
) -> None:
    library = _family()
    assert build_index(paths, library.immich(), library.model(), now=NOW, max_seconds=0) == {
        "left": 10,
        "faces": 0,
        "people": 0,
    }
    assert build_index(paths, library.immich(), library.model(), now=NOW)["measured"] == 10
    many = [(n + 100, f"2026-05-{n:02d}", [(AVERY, "Avery", face(n))]) for n in range(1, 20)]
    old = [(n + 50, f"2023-05-{n:02d}", [(AVERY, "Avery", face(n))]) for n in range(1, 20)]
    busy = Library([*many, *old])
    assert build_index(paths, busy.immich(), busy.model(), now=NOW)["measured"] == 3


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"imageWidth": 0, "imageHeight": 0, "facial-recognition": [{}]}),
        httpx.Response(200, json=[]),
    ],
)
def test_a_failing_model_names_nobody_and_is_asked_once(paths: RecallPaths, answer: Any) -> None:
    library = _family()
    build_index(paths, library.immich(), library.model(), now=NOW)
    namer = FaceNamer(paths, library.model())
    library.answer = answer
    assert namer.find(Image.new("RGB", (8, 8))) is None and "face model" in namer.error
    library.answer = [face(1)]
    assert namer.find(Image.new("RGB", (8, 8))) is None


def test_the_people_in_a_message_photo_are_named_by_their_faces(
    tmp_path: Path,
    archive: RecallPaths,  # noqa: F811
) -> None:
    library, seen = _family(), []
    build_index(archive, library.immich(), library.model(), now=NOW)
    messages = _messages(tmp_path / "messages", ["AT_1"])

    def run(**options: Any) -> dict[str, int]:
        client = _bluebubbles({"AT_1": picture()}, seen)
        return dict(
            _capture(archive, messages, client, captioner=ollama(["A lake."], []), **options).counts
        )

    # Described before there was anything to compare with, then compared once.
    assert run() == {"captioned": 1}
    library.answer = [face(2), face(90, 20)]
    assert run(faces=FaceNamer(archive, library.model())) == {"done": 1, "faces_compared": 1}
    assert run(faces=FaceNamer(archive, library.model())) == {"done": 1}
    assert seen == ["AT_1", "AT_1"]
    (event,) = _replay(archive, tmp_path / "out")
    assert "recognized by their faces, which can be wrong" in event["text"]
    assert "Avery Example. Shows (described by a local model): A lake." in event["text"]
    assert event["raw_fragment"]["people"] == ["Avery Example"]

    fresh = _messages(tmp_path / "more", ["AT_2"])
    client = _bluebubbles({"AT_2": picture()}, [])
    captioner = ollama(["A hill."], [])
    namer = FaceNamer(archive, library.model())
    result = _capture(archive, fresh, client, captioner=captioner, faces=namer)
    assert dict(result.counts) == {"captioned": 1}
    assert json.loads(result.path.read_text().splitlines()[-1])["faces"] == {
        "people": ["Avery Example"],
        "unknown": 1,
    }


def test_faces_are_not_compared_where_the_library_names_people(
    tmp_path: Path,
    archive: RecallPaths,  # noqa: F811
) -> None:
    library, data = _family(), _gps_jpeg()
    build_index(archive, library.immich(), library.model(), now=NOW)
    library.answer = [face(60)]
    messages = _messages(tmp_path / "messages", ["AT_1"])

    def run(assets: list[dict[str, Any]], **options: Any) -> dict[str, int]:
        client = _bluebubbles({"AT_1": data}, [])
        held = _library_of(assets, [])
        captioner = ollama(["A lake."], [])
        return dict(
            _capture(archive, messages, client, captioner=captioner, immich=held, **options).counts
        )

    def compared() -> list[Any]:
        sent, library.sent = library.sent, []
        return sent

    namer = FaceNamer(archive, library.model())
    assert run([_original(len(data))], faces=namer) == {"captioned": 1}
    assert run([_original(len(data))], faces=namer) == {"done": 1}
    assert compared() == []
    (event,) = _replay(archive, tmp_path / "out")
    assert "by their faces" not in event["text"]

    # Described without a library, and named there by the next run.
    messages = _messages(tmp_path / "more", ["AT_2"])
    data_2 = {"AT_2": data}
    first = _capture(archive, messages, _bluebubbles(data_2, []), captioner=ollama(["A."], []))
    assert dict(first.counts) == {"captioned": 1}
    again = _capture(
        archive,
        messages,
        _bluebubbles(data_2, []),
        captioner=ollama([], []),
        immich=_library_of([_original(len(data))], []),
        faces=namer,
    )
    assert dict(again.counts) == {"done": 1, "found_in_library": 1}
    assert compared() == []


def test_the_command_reads_a_picture_from_stdin(
    paths: RecallPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = _family()
    build_index(paths, library.immich(), library.model(), now=NOW)
    library.answer = [face(2), face(90, 20)]
    monkeypatch.setenv("RECALL_FACES_URL", "http://faces.test:3003")
    monkeypatch.setattr(FaceModel, "from_env", classmethod(lambda cls: library.model()))
    command = ["faces", "name", "--root", str(paths.root)]
    result = CliRunner().invoke(app, command, input=picture())
    assert json.loads(result.stdout) == {"names": ["Avery Example"], "unknown": 1}
    assert CliRunner().invoke(app, command, input=b"not a picture").exit_code == 1
    index_path(paths).unlink()
    result = CliRunner().invoke(app, command, input=picture())
    assert result.exit_code == 1 and "no named faces" in result.output


def test_shrunk_pictures_keep_their_shape() -> None:
    from recall.photos.caption import shrink

    assert Image.open(io.BytesIO(shrink(Image.new("RGB", (3000, 1500)), 1440))).size == (1440, 720)
