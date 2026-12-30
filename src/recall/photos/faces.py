"""Name the people in a photo by the faces the author has already named in Immich.

Immich's own face model, asked directly, turns each face into numbers. An index keeps
those of some of the library's named faces; a new face gets a name only when several of
the nearest agree. Nothing is ever uploaded to Immich or changed there. The index holds
the numbers and names of real people, so it stays in the archive, readable by its owner.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import operator
import os
import time
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from recall.connectors.immich.client import ImmichClient, ImmichError, blank
from recall.photos.caption import shrink
from recall.storage.paths import RecallPaths

# Immich's defaults, so its library faces and new ones are measured alike.
MODEL = "buffalo_l"
MIN_SCORE = 0.7
# Of the NEAREST named faces within DISTANCE, AGREE must be of one person, and anyone else
# at least MARGIN further away. Measured on a real library with siblings in it, on days no
# known face was from: 0 of 1,038 named faces got another's name, and one in eleven had none.
DISTANCE = 0.6
NEAREST = 5
AGREE = 3
MARGIN = 0.05
YEARS = 5
RECENT_MONTHS = 18


class FaceError(RuntimeError):
    """A failed exchange with the face model, or no index to compare with."""


def _overlap(a: list[float], b: list[float]) -> float:
    width = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    both = width * height
    area = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - both
    return both / area if area > 0 else 0.0


class FaceModel:
    def __init__(self, url: str, *, client: httpx.Client | None = None) -> None:
        self.url = url.rstrip("/")
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0))

    @classmethod
    def from_env(cls) -> FaceModel | None:
        url = os.getenv("RECALL_FACES_URL", "").strip()
        return cls(url) if url else None

    def close(self) -> None:
        self._client.close()

    def faces(self, picture: bytes) -> list[tuple[list[float], array]]:
        """Each face's box, as fractions of the picture, and its unit vector."""
        wanted = {
            "facial-recognition": {
                "detection": {"modelName": MODEL, "options": {"minScore": MIN_SCORE}},
                "recognition": {"modelName": MODEL},
            }
        }
        try:
            response = self._client.post(
                f"{self.url}/predict",
                data={"entries": json.dumps(wanted)},
                files={"image": picture},
            )
            if response.status_code != 200:
                raise FaceError(f"face model: HTTP {response.status_code}")
            answer = response.json()
            width, height = answer["imageWidth"], answer["imageHeight"]
            found = []
            for face in answer["facial-recognition"]:
                box, numbers = face["boundingBox"], face["embedding"]
                values = json.loads(numbers) if isinstance(numbers, str) else numbers
                length = math.sqrt(sum(value * value for value in values))
                if not length:
                    continue
                found.append(
                    (
                        [
                            box["x1"] / width,
                            box["y1"] / height,
                            box["x2"] / width,
                            box["y2"] / height,
                        ],
                        array("f", (value / length for value in values)),
                    )
                )
            return found
        except httpx.HTTPError as exc:
            raise FaceError(f"face model: {type(exc).__name__}") from None
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            raise FaceError("face model: unexpected answer") from None


def index_path(paths: RecallPaths) -> Path:
    return paths.root / "data" / "derived" / "faces.json"


def _load(paths: RecallPaths) -> dict[str, list[dict[str, Any]]]:
    """The named faces of each photo in the index, by asset ID."""
    try:
        held = json.loads(index_path(paths).read_text())
    except (OSError, ValueError):
        return {}
    return held["photos"] if held.get("model") == MODEL else {}


def _chosen(photos: Iterable[dict[str, Any]], now: datetime) -> dict[str, dict[str, Any]]:
    """Some photos of each named person: two a month lately, before that one a quarter.

    Children change, so most are recent. The same library gives the same choice.
    """
    piles: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    lately = (now - timedelta(days=30 * RECENT_MONTHS)).isoformat()
    for photo in photos:
        taken = str(photo["fileCreatedAt"])
        recent = taken >= lately
        when = taken[:7] if recent else f"{taken[:4]}q{(int(taken[5:7]) - 1) // 3}"
        for person in photo["people"]:
            if blank(person.get("name")) and not person.get("isHidden"):
                piles[(str(person["id"]), when)].append(photo)
    chosen = {}
    for (_, when), pile in piles.items():
        pile.sort(key=lambda photo: hashlib.sha256(photo["id"].encode()).digest())
        for photo in pile[: 1 if "q" in when else 2]:
            chosen[photo["id"]] = photo
    return chosen


def build_index(
    paths: RecallPaths,
    client: ImmichClient,
    model: FaceModel,
    *,
    max_seconds: float = 600.0,
    now: datetime | None = None,
) -> Counter[str]:
    """Bring the index in line with who is named in the library now.

    A photo is measured once. Names come from Immich every time, so a corrected or removed
    one is followed. A run cut short keeps what it has for the next.
    """
    now = now or datetime.now(timezone.utc)
    version, owner = client.version(), client.owner_id()
    first = now - timedelta(days=365 * YEARS)
    photos = [
        item
        for items, _ in client.search_taken(
            version,
            taken_from=first.strftime("%Y-%m-%dT00:00:00.000Z"),
            taken_before=now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            page_size=1000,
        )
        for item in items
        if item.get("type") == "IMAGE"
        and item.get("people")
        and blank(item.get("id"))
        and blank(item.get("fileCreatedAt"))
        and blank(item.get("ownerId")) == owner
        and not item.get("isTrashed")
    ]
    held, kept, counts = _load(paths), {}, Counter()
    deadline = time.monotonic() + max_seconds
    for asset_id, photo in _chosen(photos, now).items():
        named = {
            str(person["id"]): blank(person.get("name"))
            for person in photo["people"]
            if not person.get("isHidden")
        }
        rows = held.get(asset_id)
        if rows is None or {row["person"] for row in rows} - named.keys():
            if time.monotonic() >= deadline:
                counts["left"] += 1
                continue
            try:
                rows = _measured(client, model, asset_id)
            except ImmichError:
                counts["failed"] += 1
                continue
            counts["measured"] += 1
        kept[asset_id] = [
            {**row, "name": name} for row in rows if (name := named.get(row["person"]))
        ]
    counts["faces"] = sum(map(len, kept.values()))
    counts["people"] = len({row["name"] for rows in kept.values() for row in rows})
    path = index_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    with os.fdopen(os.open(part, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as out:
        json.dump({"model": MODEL, "photos": kept}, out)
    part.replace(path)
    return counts


def _measured(client: ImmichClient, model: FaceModel, asset_id: str) -> list[dict[str, Any]]:
    """The faces of a library photo that Immich gives to a person."""
    known = []
    for face in client.faces(asset_id):
        person = face.get("person") or {}
        width, height = face.get("imageWidth"), face.get("imageHeight")
        if blank(person.get("id")) and width and height:
            box = [face[f"boundingBox{side}"] for side in ("X1", "Y1", "X2", "Y2")]
            sides = (width, height, width, height)
            known.append(
                ([v / side for v, side in zip(box, sides, strict=True)], str(person["id"]))
            )
    if not known:
        return []
    rows = []
    for box, vector in model.faces(client.preview(asset_id)):
        overlap, person = max((_overlap(box, other), person) for other, person in known)
        if overlap > 0.5:
            rows.append({"person": person, "face": base64.b64encode(vector.tobytes()).decode()})
    return rows


class FaceNamer:
    """Names faces from the index. Asks no more after a failure."""

    def __init__(self, paths: RecallPaths, model: FaceModel) -> None:
        self._model = model
        self._known = [
            (row["name"], array("f", base64.b64decode(row["face"])))
            for rows in _load(paths).values()
            for row in rows
        ]
        self.error: str | None = None if self._known else "no named faces in the index"

    def find(self, image: Image.Image) -> dict[str, Any] | None:
        """Who is in IMAGE, and how many faces nobody could be named for."""
        if self.error is not None:
            return None
        try:
            found = [self._who(vector) for _, vector in self._model.faces(shrink(image, 1440))]
        except FaceError as exc:
            self.error = str(exc)
            return None
        # Nobody is in a photo twice: two alike are one person and somebody like them.
        names = {match[1] for match in found if match}
        return {"people": sorted(names), "unknown": len(found) - len(names)}

    def _who(self, vector: array) -> tuple[float, str] | None:
        near = sorted((1 - sum(map(operator.mul, vector, known)), n) for n, known in self._known)
        votes = Counter(name for distance, name in near[:NEAREST] if distance <= DISTANCE)
        closest, name = near[0]
        if votes[name] < AGREE:
            return None
        other = next((distance for distance, who in near if who != name), math.inf)
        return (closest, name) if other - closest >= MARGIN else None
