from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def cache_error(path: Path, artifact: dict[str, Any]) -> str | None:
    """Check acquired bytes without changing evidence or attempting repair."""
    if not path.is_file():
        return "Artifact cache bytes missing or not a regular file"
    expected = (artifact.get("checksums") or {}).get("sha256")
    if not expected:
        return "Artifact cache unverifiable: missing SHA-256 checksum"
    try:
        size = artifact.get("size_bytes")
        if size is not None and path.stat().st_size != size:
            return "Artifact cache size mismatch"
        with path.open("rb") as handle:
            actual = hashlib.file_digest(handle, "sha256").hexdigest()
        if actual != expected:
            return "Artifact cache SHA-256 mismatch"
    except OSError:
        return "Artifact cache bytes unreadable"
    return None
