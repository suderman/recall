from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import typer

from recall.config import resolve_root
from recall.connectors.email.notmuch import NotmuchCommandError
from recall.storage.paths import RecallPaths
from recall.waiting import SOURCES, render_waiting, waiting


def default_replays(root: Path) -> list[Path]:
    """Every replay beside the archive, in name order, as the nightly indexes them."""
    replays = root.parent / "replays"
    return sorted(path for path in replays.iterdir() if path.is_dir()) if replays.is_dir() else []


def waiting_command(
    root: Path | None = typer.Option(None, "--root", help="Archive with the people database."),
    include_root: list[Path] | None = typer.Option(
        None, "--include-root", help="Replays to read; default: every replay beside the archive."
    ),
    days: float = typer.Option(7, "--days", min=0.01, help="How far back to look."),
    sources: list[str] | None = typer.Option(
        None, "--source", help=f"Limit to these sources: {', '.join(SOURCES)}."
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List conversations where someone else spoke last and you have not answered.

    One-to-one chats count whenever the other person spoke last; group chats only when
    you were mentioned, replied to, or someone answered a Slack thread you posted in.
    Email comes live from notmuch: inbox mail to you, unanswered, from someone you have
    written to before. Writing, a tapback or a reaction counts as answering.
    """
    archive = resolve_root(root)
    roots = [archive, *(include_root or default_replays(archive))]
    unknown = set(sources or []) - set(SOURCES)
    if unknown:
        raise typer.BadParameter(f"Unknown source: {', '.join(sorted(unknown))}")
    since = datetime.now(timezone.utc) - timedelta(days=days)
    try:
        items = waiting(
            [RecallPaths.from_root(path) for path in roots],
            people=RecallPaths.from_root(archive),
            since=since,
            sources=sources or SOURCES,
        )
    except NotmuchCommandError as exc:
        raise typer.BadParameter(f"{exc}; pass --source to skip email") from exc
    if as_json:
        typer.echo(json.dumps([item.to_record() for item in items], ensure_ascii=False, indent=2))
    else:
        typer.echo(render_waiting(items, since=since), nl=False)
