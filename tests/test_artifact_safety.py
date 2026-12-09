from __future__ import annotations

import hashlib

import pytest

from recall.normalize.artifacts import NormalizedArtifact
from recall.normalize.rebuild import _preserve_input_downloads
from recall.storage.jsonl import read_jsonl, write_artifact_metadata, write_jsonl
from recall.storage.paths import RecallPaths

DAY = "2026-03-31"
OLD = b"previous good bytes"


def setup(paths, source, *, imported=False):
    blob = paths.artifacts_blobs / source / "2026" / DAY / "artifact_a--fixture.bin"
    if imported:
        blob = paths.raw / "bluebubbles/imports/bundle/fixture.bin"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(OLD)
    row = {
        "artifact_id": "artifact_a",
        "source": source,
        "kind": "document",
        "account": "personal",
        "source_object_id": "991",
        "event_ids": [],
        "filename": "fixture.bin",
        "local_path": paths.relative_to_root(blob),
        "size_bytes": len(OLD),
        "checksums": {"sha256": hashlib.sha256(OLD).hexdigest()},
        "download_status": "imported" if imported else "downloaded",
        "last_error": None,
        "remote_locators": [{"kind": "url_private_download", "value": "https://fake.invalid/blob"}],
    }
    write_jsonl(paths.artifact_metadata_path(source, DAY), [row])
    return blob, row


@pytest.mark.parametrize("imported", [False, True])
def test_normalize_and_rebuild_keep_acquired_integrity_metadata(tmp_path, imported):
    paths = RecallPaths.from_root(tmp_path)
    blob, row = setup(paths, "bluebubbles", imported=imported)
    observation = NormalizedArtifact(
        artifact_id=row["artifact_id"], source="bluebubbles", kind="document", size_bytes=999
    )
    write_artifact_metadata(paths, source="bluebubbles", date=DAY, artifacts=[observation])
    after = read_jsonl(paths.artifact_metadata_path("bluebubbles", DAY))[0]
    assert after["size_bytes"] == len(OLD)
    assert after["checksums"] == row["checksums"]
    replay = observation.to_record()
    _preserve_input_downloads(paths, "bluebubbles", [replay])
    assert replay["size_bytes"] == len(OLD)
    assert replay["checksums"] == row["checksums"]
    assert replay["local_path"] == str(blob)
