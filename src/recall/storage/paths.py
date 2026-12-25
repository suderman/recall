from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RecallPaths:
    root: Path
    config: Path
    sources_config: Path
    entity_resolution_config: Path
    data: Path
    raw: Path
    normalized: Path
    artifacts: Path
    artifacts_metadata: Path
    artifacts_blobs: Path
    entities: Path
    derived: Path
    state: Path
    connectors_state: Path
    cursors: Path
    dedupe: Path
    database: Path

    @classmethod
    def from_root(cls, root: Path) -> "RecallPaths":
        root = root.expanduser().resolve()
        data = root / "data"
        state = data / "state"

        return cls(
            root=root,
            config=root / "config",
            sources_config=root / "config" / "sources",
            entity_resolution_config=root / "config" / "entity-resolution",
            data=data,
            raw=data / "raw",
            normalized=data / "normalized",
            artifacts=data / "artifacts",
            artifacts_metadata=data / "artifacts" / "metadata",
            artifacts_blobs=data / "artifacts" / "blobs",
            entities=data / "entities",
            derived=data / "derived",
            state=state,
            connectors_state=state / "connectors",
            cursors=state / "cursors",
            dedupe=state / "dedupe",
            database=state / "recall.sqlite3",
        )

    def ensure_directories(self) -> None:
        for directory in (
            self.config,
            self.sources_config,
            self.entity_resolution_config,
            self.data,
            self.raw,
            self.normalized,
            self.artifacts,
            self.artifacts_metadata,
            self.artifacts_blobs,
            self.entities,
            self.derived,
            self.state,
            self.connectors_state,
            self.cursors,
            self.dedupe,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def normalized_event_path(self, date: str) -> Path:
        return self.normalized / date[:4] / f"{date}.jsonl"

    def artifact_metadata_path(self, source: str, date: str) -> Path:
        return self.artifacts_metadata / source / date[:4] / f"{date}.jsonl"

    def raw_capture_dir(self, source: str, date: str) -> Path:
        return self.raw / source / date

    def raw_capture_dirs(self, source: str) -> list[Path]:
        """All capture days, in order. Late arrivals can be far from their event day."""
        directory = self.raw / source
        if not directory.exists():
            return []
        days = []
        for path in directory.iterdir():
            try:
                day = date.fromisoformat(path.name)
            except ValueError:
                continue
            if day.isoformat() == path.name and path.is_dir():
                days.append(path)
        return sorted(days)

    def raw_capture_files(self, source: str, filename: str) -> list[Path]:
        return [path for day in self.raw_capture_dirs(source) if (path := day / filename).is_file()]

    def raw_capture_signature(self, source: str, filename: str) -> tuple[tuple[str, int, int], ...]:
        """Cache key for the latest observation across capture days."""
        signature = []
        for path in self.raw_capture_files(source, filename):
            stat = path.stat()
            signature.append((str(path), stat.st_size, stat.st_mtime_ns))
        return tuple(signature)

    def raw_import_dir(self, source: str, import_id: str) -> Path:
        return self.raw / source / "imports" / import_id

    def relative_to_root(self, path: Path) -> str:
        resolved = path.resolve()
        # Isolated replay reads raw evidence from a different, authoritative root.
        if not resolved.is_relative_to(self.root):
            return resolved.as_posix()
        return resolved.relative_to(self.root).as_posix()
