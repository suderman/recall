"""Read-only Immich client for Immich 3.x and 4.x.

Only the routes in ``ROUTES`` can be called; originals, video, downloads and every write
are refused before any request leaves. Album routes are left out because listing albums
makes Immich update their thumbnails. Paging never reads ``assets.total``, which Immich 4
removed: 3.2 and later page by ``cursor``/``nextCursor``, 3.0 and 3.1 by ``page``/``nextPage``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

# Every route this client may call, as (method, path pattern).
ROUTES = (
    ("GET", re.compile(r"/server/version")),
    ("GET", re.compile(r"/api-keys/me")),
    ("GET", re.compile(r"/users/me")),
    ("POST", re.compile(r"/search/metadata")),
    ("GET", re.compile(r"/faces")),
    ("GET", re.compile(r"/assets/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/thumbnail")),
)
REQUIRED_PERMISSIONS = frozenset({"asset.read", "asset.view", "user.read"})
PAGE_SIZE = 250
MAX_PREVIEW_BYTES = 25 * 1024 * 1024


class ImmichError(RuntimeError):
    """A refused, failed or unexpected Immich exchange. Never carries the key."""


@dataclass(frozen=True, slots=True)
class ServerVersion:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def paging(self) -> str:
        if self.major == 3 and self.minor < 2:
            return "page"
        if self.major in (3, 4):
            return "cursor"
        raise ImmichError(f"Unsupported Immich version {self}; Recall supports 3.x and 4.x")


def origin(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ImmichError("IMMICH_URL must be an http(s) origin such as https://photos.example")
    return f"{parts.scheme}://{parts.netloc}"


def blank(value: Any) -> str | None:
    """Immich 3 sends "" where Immich 4 sends null; both mean no value."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class ImmichClient:
    def __init__(
        self,
        url: str,
        key: str,
        *,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not key.strip():
            raise ImmichError("IMMICH_API_KEY is empty")
        self.origin = origin(url)
        self._key = key.strip()
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        try:
            with self._send(method, path, body=body, params=params) as response:
                response.read()
                return response.json()
        except ValueError:
            raise ImmichError(f"Immich {method} {path}: response is not JSON") from None

    @contextmanager
    def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        accept: str = "application/json",
    ) -> Iterator[httpx.Response]:
        if not any(method == allowed and pattern.fullmatch(path) for allowed, pattern in ROUTES):
            raise ImmichError(f"Refusing Immich route {method} {path}")
        try:
            with self._client.stream(
                method,
                f"{self.origin}/api{path}",
                params=params,
                json=body,
                follow_redirects=False,
                headers={
                    "x-api-key": self._key,
                    "accept": accept,
                    "content-type": "application/json",
                },
            ) as response:
                if response.status_code != 200:
                    raise ImmichError(f"Immich {method} {path}: HTTP {response.status_code}")
                yield response
        except httpx.HTTPError as exc:
            raise ImmichError(f"Immich {method} {path}: {type(exc).__name__}") from None

    def version(self) -> ServerVersion:
        data = self._call("GET", "/server/version")
        try:
            return ServerVersion(int(data["major"]), int(data["minor"]), int(data["patch"]))
        except (KeyError, TypeError, ValueError):
            raise ImmichError("Immich /server/version: unexpected response") from None

    def check_permissions(self) -> list[str]:
        """The key's permissions, or ImmichError when one is missing.

        A key shared with another app may allow more. ``ROUTES`` is what keeps this
        client read-only, whatever the key can do.
        """
        data = self._call("GET", "/api-keys/me")
        permissions = data.get("permissions") if isinstance(data, dict) else None
        if not isinstance(permissions, list):
            raise ImmichError("Immich /api-keys/me: unexpected response")
        granted = {str(value) for value in permissions}
        missing = sorted(REQUIRED_PERMISSIONS - granted)
        if missing and "all" not in granted:
            raise ImmichError(f"Immich key lacks: {', '.join(missing)}")
        return sorted(granted)

    def owner_id(self) -> str:
        data = self._call("GET", "/users/me")
        owner = blank(data.get("id")) if isinstance(data, dict) else None
        if owner is None:
            raise ImmichError("Immich /users/me: no user ID")
        return owner

    def faces(self, asset_id: str) -> list[dict[str, Any]]:
        """The faces Immich found in a photo, each with the person it gave it to."""
        found = self._call("GET", "/faces", params={"id": asset_id})
        if not isinstance(found, list) or not all(isinstance(face, dict) for face in found):
            raise ImmichError("Immich /faces: unexpected response")
        return found

    def preview(self, asset_id: str) -> bytes:
        """The resized preview Immich already made for its own web page."""
        path = f"/assets/{asset_id}/thumbnail"
        data = bytearray()
        with self._send("GET", path, params={"size": "preview"}, accept="image/*") as response:
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > MAX_PREVIEW_BYTES:
                    raise ImmichError("Immich preview is too large")
                data.extend(chunk)
        return bytes(data)

    def find_original(
        self, version: ServerVersion, checksum: str, owner_id: str
    ) -> dict[str, Any] | None:
        """The one library photo whose original file has this base64 SHA-1, with people."""
        if version.paging != "cursor":
            return None
        body = {
            "size": 2,
            "withExif": True,
            "withPeople": True,
            "filter": {
                "checksum": {"eq": checksum},
                "visibility": {"eq": "timeline"},
                "type": {"eq": "IMAGE"},
            },
        }
        data = self._call("POST", "/search/metadata", body=body)
        assets = data.get("assets") if isinstance(data, dict) else None
        items = assets.get("items") if isinstance(assets, dict) else None
        if not isinstance(items, list):
            raise ImmichError("Immich /search/metadata: no assets.items")
        found = [
            item
            for item in items
            if isinstance(item, dict)
            and item.get("checksum") == checksum
            and blank(item.get("ownerId")) == owner_id
            and blank(item.get("id"))
            and not item.get("isTrashed")
        ]
        return found[0] if len(found) == 1 else None

    def find_taken(
        self, version: ServerVersion, image: dict[str, Any], owner_id: str
    ) -> dict[str, Any] | None:
        """The one library photo IMAGE is a copy of, by when and with what it was taken.

        A phone can strip the location from a photo it shares, so its checksum matches
        nothing while its second, camera and byte count still do. A copy saved again keeps
        only its pixel size. Two that fit equally well are no answer.
        """
        if not image.get("local_time") or not image.get("camera"):
            return None
        taken = datetime.fromisoformat(image["local_time"])
        first = last = taken
        if offset := image.get("offset"):
            first = last = taken - datetime.strptime(offset, "%z").utcoffset()
        else:
            first, last = taken - timedelta(hours=14), taken + timedelta(hours=14)
        found = []
        for items, _ in self.search_taken(
            version,
            taken_from=f"{first.isoformat()}.000Z",
            taken_before=f"{(last + timedelta(seconds=1)).isoformat()}.000Z",
        ):
            for item in items:
                exif = item.get("exifInfo") or {}
                if (
                    item.get("type") == "IMAGE"
                    and str(item.get("localDateTime") or "")[:19] == image["local_time"]
                    and blank(exif.get("model")) == image["camera"]
                    and blank(item.get("ownerId")) == owner_id
                    and blank(item.get("id"))
                    and not item.get("isTrashed")
                ):
                    found.append((item, exif))
        same = [item for item, exif in found if exif.get("fileSizeInByte") == image["bytes"]]
        if not same:
            pixels = sorted((image["width"], image["height"]))
            same = [
                item
                for item, exif in found
                if sorted((exif.get("exifImageWidth") or 0, exif.get("exifImageHeight") or 0))
                == pixels
            ]
        return same[0] if len(same) == 1 else None

    def search_taken(
        self,
        version: ServerVersion,
        *,
        taken_from: str,
        taken_before: str,
        page_size: int = PAGE_SIZE,
    ) -> Iterator[tuple[list[dict[str, Any]], bool]]:
        """Yield each page and whether another page is available, without fetching it."""
        mode = version.paging
        common: dict[str, Any] = {"size": page_size, "withExif": True, "withPeople": True}
        if mode == "cursor":
            common["filter"] = {
                "takenAt": {"gte": taken_from, "lt": taken_before},
                "visibility": {"eq": "timeline"},
                "type": {"in": ["IMAGE", "VIDEO"]},
            }
        else:
            # 3.0 and 3.1 have flat fields, an inclusive takenBefore and a single type.
            common.update(takenAfter=taken_from, takenBefore=taken_before, visibility="timeline")
        token: str | None = None
        seen: set[str] = set()
        while True:
            body = dict(common)
            if token is not None:
                body["cursor" if mode == "cursor" else "page"] = (
                    token if mode == "cursor" else int(token)
                )
            data = self._call("POST", "/search/metadata", body=body)
            assets = data.get("assets") if isinstance(data, dict) else None
            items = assets.get("items") if isinstance(assets, dict) else None
            if not isinstance(items, list):
                raise ImmichError("Immich /search/metadata: no assets.items")
            token = blank(assets.get("nextCursor" if mode == "cursor" else "nextPage"))
            yield items, token is not None
            if token is None:
                return
            if token in seen:
                raise ImmichError("Immich /search/metadata repeated a page token")
            seen.add(token)
