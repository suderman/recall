from __future__ import annotations

import json
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import typer

from recall.config import resolve_root
from recall.storage.paths import RecallPaths
from recall.storage.references import resolve_reference
from recall.synthesize.generate import (
    DEFAULT_MODEL,
    _read_revision,
    build_journals,
)
from recall.synthesize.journal import (
    DEFAULT_MAX_INPUT_BYTES,
    inspect_packet,
    prepare_journal,
)
from recall.synthesize.selection import RULE


def build(
    first: str = typer.Option(..., "--from"),
    last: str = typer.Option(..., "--to"),
    author: str = typer.Option(..., "--author"),
    output: Path = typer.Option(Path("~/org/journal"), "--output"),
    timezone_name: str = typer.Option("America/Edmonton", "--timezone"),
    model: str = typer.Option(DEFAULT_MODEL, "--model", envvar="RECALL_JOURNAL_MODEL"),
    regenerate: bool = typer.Option(False, "--regenerate"),
    root: Path | None = typer.Option(None, "--root"),
    include_root: list[Path] | None = typer.Option(None, "--include-root"),
    people_root: Path | None = typer.Option(
        None, "--people-root", help="Read Recall identities and author naming preferences."
    ),
    select: str | None = typer.Option(
        None, "--select", help=f"Apply a named selection rule to each day: default ({RULE})."
    ),
    max_input_bytes: int = typer.Option(
        DEFAULT_MAX_INPUT_BYTES,
        "--max-input-bytes",
        min=1,
        help=f"UTF-8 user plus system prompt budget (default {DEFAULT_MAX_INPUT_BYTES}).",
    ),
    node_executable: Path = typer.Option(
        ...,
        "--node-executable",
        envvar="RECALL_NODE_EXECUTABLE",
        help="Configured absolute Node executable.",
    ),
    pi_sdk: Path = typer.Option(
        ..., "--pi-sdk", envvar="RECALL_PI_SDK", help="Configured absolute Pi SDK entry module."
    ),
) -> None:
    """Generate cited journals through Pi; resume cached days and protect manual edits."""
    try:
        rows = build_journals(
            RecallPaths.from_root(resolve_root(root)),
            first=first,
            last=last,
            author=author,
            output=output,
            timezone_name=timezone_name,
            model=model,
            regenerate=regenerate,
            include_roots=[RecallPaths.from_root(path) for path in include_root or []],
            people_root=RecallPaths.from_root(people_root) if people_root is not None else None,
            select=select,
            max_input_bytes=max_input_bytes,
            node_executable=node_executable,
            pi_sdk=pi_sdk,
        )
    except (ValueError, OSError, ZoneInfoNotFoundError, subprocess.TimeoutExpired) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    for row in rows:
        typer.echo(f"{row['date']} {row['status']} {row['path']}")
        typer.echo(f"Revision: {row['revision']}")


def inspect(
    packet: Path | None = typer.Option(None, "--packet"),
    revision: Path | None = typer.Option(None, "--revision"),
    require_current: bool = typer.Option(
        False, "--require-current", help="Also require all recorded input hashes to match."
    ),
) -> None:
    """Check immutable packet/revision hashes and current citations. Never write or call a model."""
    if (packet is None) == (revision is None):
        raise typer.BadParameter("Choose exactly one of --packet or --revision")
    try:
        if revision is not None:
            record, _ = _read_revision(revision)
            packet = Path(record["packet"])
        assert packet is not None
        result = inspect_packet(packet)
        if revision is not None:
            result["revision"] = str(resolve_reference(revision))
        typer.echo(json.dumps(result, ensure_ascii=True, indent=2))
        if result["unresolved_citations"] or (
            require_current and result["input_status"] != "unchanged"
        ):
            raise typer.Exit(1)
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def prepare(
    day: str = typer.Option(..., "--date"),
    author: str = typer.Option(..., "--author"),
    timezone_name: str = typer.Option("UTC", "--timezone"),
    root: Path | None = typer.Option(None, "--root"),
    include_root: list[Path] | None = typer.Option(None, "--include-root"),
    people_root: Path | None = typer.Option(
        None, "--people-root", help="Read Recall identities and author naming preferences."
    ),
) -> None:
    """Snapshot evidence and instructions locally. Does not call an LLM."""
    try:
        result = prepare_journal(
            RecallPaths.from_root(resolve_root(root)),
            day=day,
            author=author,
            timezone_name=timezone_name,
            include_roots=[RecallPaths.from_root(path) for path in include_root or []],
            people_root=RecallPaths.from_root(people_root) if people_root is not None else None,
        )
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(result)
