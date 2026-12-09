from __future__ import annotations

import json
import re
from datetime import date as calendar_date
from pathlib import Path
from typing import Any

import typer

from recall.config import resolve_root
from recall.storage.blobs import cache_error
from recall.storage.jsonl import read_jsonl
from recall.storage.paths import RecallPaths
from recall.storage.references import resolve_reference


def _paths_for(root: Path | None) -> RecallPaths:
    return RecallPaths.from_root(resolve_root(root))


def _missing_artifact_metadata_message(paths: RecallPaths, *, source: str, date: str) -> str:
    artifact_path = paths.artifact_metadata_path(source, date)
    return (
        f"No {source} artifact metadata found for {date} at {artifact_path}. "
        f"Run 'recall normalize {source} --date {date}' first."
    )


def _render_artifact(artifact: dict[str, Any]) -> list[str]:
    label = artifact.get("filename") or artifact.get("source_object_id") or "-"
    artifact_id = artifact.get("artifact_id") or "-"
    download_status = artifact.get("download_status") or "-"
    event_ids = ",".join(artifact.get("event_ids", [])) or "-"
    local_path = artifact.get("local_path") or "-"
    last_error = artifact.get("last_error") or "-"
    checksums = artifact.get("checksums") or {}
    checksum_text = ",".join(f"{name}:{value}" for name, value in sorted(checksums.items())) or "-"
    remote_locators = (
        ",".join(locator["kind"] for locator in artifact.get("remote_locators", [])) or "-"
    )
    raw_ref = artifact.get("raw_ref")
    raw_ref_text = json.dumps(raw_ref, ensure_ascii=True, sort_keys=True) if raw_ref else "-"

    lines = [
        f"- {artifact['source']}:{artifact['kind']} {label}",
        f"  artifact_id={artifact_id} download_status={download_status}",
        f"  event_ids={event_ids} remote_locators={remote_locators}",
        f"  local_path={local_path} checksums={checksum_text}",
        f"  last_error={last_error}",
        f"  raw_ref={raw_ref_text}",
    ]
    return lines


def show_artifacts(
    date: str = typer.Option(..., "--date", help="Date to inspect in YYYY-MM-DD format."),
    source: str = typer.Option("slack", "--source", help="Artifact source to inspect."),
    root: Path | None = typer.Option(
        None,
        "--root",
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Workspace root to use.",
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Maximum artifacts to print."),
    as_json: bool = typer.Option(False, "--json", help="Print matching artifacts as JSON."),
) -> None:
    """Show normalized artifact metadata for one day."""

    paths = _paths_for(root)
    artifact_path = paths.artifact_metadata_path(source, date)
    if not artifact_path.exists():
        raise typer.BadParameter(
            _missing_artifact_metadata_message(paths, source=source, date=date)
        )

    artifacts = read_jsonl(artifact_path)
    if limit is not None:
        artifacts = artifacts[:limit]

    if as_json:
        typer.echo(json.dumps(artifacts, indent=2, ensure_ascii=True, sort_keys=True))
        return

    typer.echo(f"date={date}")
    typer.echo(f"source={source}")
    typer.echo(f"artifacts_path={artifact_path}")
    typer.echo(f"count={len(artifacts)}")
    for artifact in artifacts:
        for line in _render_artifact(artifact):
            typer.echo(line)


def _verify_artifact(row: Any, paths: RecallPaths, source: str) -> dict[str, Any]:
    if not isinstance(row, dict) or row.get("source") != source:
        raise ValueError("Invalid artifact metadata")
    artifact_id = row.get("artifact_id")
    local = row.get("local_path")
    size = row.get("size_bytes")
    checksums = row.get("checksums", {})
    if checksums is None:
        checksums = {}
    status = row.get("download_status")
    if (
        not isinstance(artifact_id, str)
        or not artifact_id
        or (local is not None and (not isinstance(local, str) or not local))
        or (size is not None and (type(size) is not int or size < 0))
        or not isinstance(checksums, dict)
        or status
        not in {"downloaded", "imported", "not_requested", "failed", "not_available", "deferred"}
    ):
        raise ValueError("Invalid artifact metadata")
    sha = checksums.get("sha256")
    if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)):
        raise ValueError("Invalid artifact metadata")
    item = {"artifact_id": artifact_id, "local_path": local, "resolved_local_path": None}
    if local is None:
        error = (
            "Artifact cache missing local_path" if status in {"downloaded", "imported"} else None
        )
        return {**item, "verification": "invalid" if error else "not_acquired", "error": error}
    recorded = Path(local)
    if not recorded.is_absolute():
        recorded = paths.root / recorded
    try:
        physical = resolve_reference(recorded)
    except ValueError:
        return {**item, "verification": "unverifiable", "error": "Invalid relocation map"}
    error = cache_error(physical, row)
    return {
        **item,
        "resolved_local_path": str(physical),
        "verification": "unverifiable"
        if error and "unverifiable" in error
        else "invalid"
        if error
        else "valid",
        "error": error,
    }


def verify_artifacts(
    date: str = typer.Option(..., "--date", help="Metadata date in YYYY-MM-DD format."),
    source: str = typer.Option("slack", "--source", help="Artifact source to verify."),
    root: Path | None = typer.Option(None, "--root", resolve_path=True),
    as_json: bool = typer.Option(False, "--json", help="Print the verification report as JSON."),
) -> None:
    """Verify recorded local bytes without credentials, acquisition or repair."""
    try:
        if calendar_date.fromisoformat(date).isoformat() != date or not re.fullmatch(
            r"[a-z][a-z0-9_-]*", source
        ):
            raise ValueError("Invalid scope")
    except ValueError as exc:
        raise typer.BadParameter("Use a source name and date in YYYY-MM-DD format") from exc
    paths = _paths_for(root)
    metadata = paths.artifact_metadata_path(source, date)
    artifacts = []
    errors = []
    try:
        with metadata.open(encoding="utf-8") as stream:
            for line, text in enumerate(stream, 1):
                if not text.strip():
                    continue
                try:
                    item = _verify_artifact(json.loads(text), paths, source)
                except (ValueError, TypeError):
                    errors.append({"kind": "metadata_record_invalid", "line": line})
                    continue
                artifacts.append({"line": line, **item})
    except (OSError, UnicodeError):
        errors.append({"kind": "metadata_unreadable"})
    counts = {
        state: sum(item["verification"] == state for item in artifacts)
        for state in ("valid", "invalid", "unverifiable", "not_acquired")
    }
    report = {
        "source": source,
        "date": date,
        "metadata_path": str(metadata),
        "counts": counts,
        "artifacts": artifacts,
        "errors": errors,
        "verification_note": "Matching recorded integrity does not prove source completeness.",
    }
    if as_json:
        typer.echo(json.dumps(report, indent=2, ensure_ascii=True, sort_keys=True))
    else:
        typer.echo(f"source={source} date={date} metadata_path={metadata}")
        for state, count in counts.items():
            typer.echo(f"{state}={count}")
        for item in artifacts:
            label = json.dumps(item["artifact_id"], ensure_ascii=True)
            typer.echo(f"{label}: {item['verification']} {item['error'] or ''}")
        for error in errors:
            typer.echo(f"error={error['kind']} line={error.get('line', '-')}")
        typer.echo(report["verification_note"])
    if counts["invalid"] or counts["unverifiable"] or errors:
        raise typer.Exit(1)
