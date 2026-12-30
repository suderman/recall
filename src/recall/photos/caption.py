"""Describe a photo with a vision model on the local network. Images are never stored."""

from __future__ import annotations

import base64
import io
import os
import re
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any, TypeVar

import httpx
from PIL import Image, ImageOps

MODEL = "mistral-small3.2:24b"
PROMPT_VERSION = "v1"
PROMPT = (
    "Write one or two short factual sentences about this photo. Cover only the setting, what is "
    "happening, and roughly how many adults and children there are. If it is a screenshot, a "
    "document or a picture of text, write one sentence saying what kind it is and its general "
    "topic, without repeating any names, addresses, numbers, codes or email addresses from it. "
    "Refer to people only as adults or children, and say nothing about clothing, swimwear, "
    "bodies, faces, expressions or age; mention a uniform only to name the sport or team. Do "
    "not guess names or locations. Never mention what is missing. Reply with the sentences only."
)
# Models say what a photo lacks even when told not to; it only misleads a journal.
ABSENT = re.compile(
    r"(?i)^(?:there (?:is|are) no\b|no (?:\w+ ){0,4}(?:is|are) (?:visible|present|readable)\b)"
)
MAX_CHARS = 600
# Photos described, and shown to the journal, per day; a busier day is sampled evenly.
PER_DAY = 40
T = TypeVar("T")


def evenly(items: Sequence[T], count: int) -> list[T]:
    """At most COUNT items spread over the whole sequence, in order."""
    if count <= 0:
        return []
    if len(items) <= count:
        return list(items)
    return [items[(2 * i + 1) * len(items) // (2 * count)] for i in range(count)]


def sample(
    rows: Iterable[T], *, key: Callable[[T], Any], first: Callable[[T], bool], limit: int
) -> list[T]:
    """Up to LIMIT rows in KEY order: those FIRST marks, then an even spread of the rest."""
    ordered = sorted(rows, key=key)
    marked = evenly([row for row in ordered if first(row)], limit)
    rest = [row for row in ordered if not first(row)]
    return sorted([*marked, *evenly(rest, limit - len(marked))], key=key)


def shrink(image: Image.Image, side: int = 1280) -> bytes:
    """An upright JPEG small enough for the model, without the original's metadata."""
    upright = ImageOps.exif_transpose(image).convert("RGB")
    upright.thumbnail((side, side))
    clean = Image.new("RGB", upright.size)
    clean.paste(upright)
    buffer = io.BytesIO()
    clean.save(buffer, "JPEG", quality=88)
    return buffer.getvalue()


class Captioner:
    """Captions through Ollama. Stops asking after two failures in a row or the deadline."""

    def __init__(
        self,
        url: str,
        model: str = MODEL,
        *,
        max_seconds: float = 600.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.url, self.model = url.rstrip("/"), model
        # Loading the model can take a minute; finding a dead host should not.
        self._client = client or httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0))
        self._deadline = time.monotonic() + max_seconds
        self._failures = 0
        self.made = 0
        self.error: str | None = None

    @classmethod
    def from_env(cls, **options: Any) -> Captioner | None:
        url = os.getenv("RECALL_VISION_URL", "").strip()
        model = os.getenv("RECALL_VISION_MODEL", "").strip() or MODEL
        return cls(url, model, **options) if url else None

    @property
    def available(self) -> bool:
        return self._failures < 2 and time.monotonic() < self._deadline

    def caption(self, image: Image.Image) -> dict[str, str] | None:
        if not self.available:
            return None
        picture = base64.b64encode(shrink(image)).decode()
        try:
            response = self._client.post(
                f"{self.url}/api/generate",
                json={
                    "model": self.model,
                    "prompt": PROMPT,
                    "images": [picture],
                    "stream": False,
                    "keep_alive": "2m",
                    "options": {"temperature": 0, "num_predict": 160, "num_ctx": 4096},
                },
            )
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            answer = response.json()["response"]
            if not isinstance(answer, str):
                raise ValueError("invalid caption")
            text = " ".join(answer.split())
            sentences = re.split(r"(?<=[.!?]) (?=[A-Z])", text)
            kept = " ".join(part for part in sentences if not ABSENT.match(part))
            text = (kept or text)[:MAX_CHARS]
            if not text:
                raise ValueError("empty caption")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            self._failures += 1
            self.error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return None
        self._failures = 0
        self.made += 1
        return {"text": text, "model": self.model, "prompt": PROMPT_VERSION}

    def close(self) -> None:
        """Free the graphics card, which a desktop shares."""
        if self.made:
            try:
                self._client.post(
                    f"{self.url}/api/generate", json={"model": self.model, "keep_alive": 0}
                )
            except httpx.HTTPError:
                pass
        self._client.close()
