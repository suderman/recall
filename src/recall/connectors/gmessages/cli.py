from __future__ import annotations

from pathlib import Path

import typer

from recall.config import resolve_root
from recall.connectors.gmessages.capture import capture_gmessages, default_store
from recall.connectors.gmessages.normalize import sync_gmessages_entities
from recall.storage.paths import RecallPaths


def capture_gmessages_command(
    store: Path | None = typer.Option(
        None, "--store", help="gmcli store (default: $GMCLI_STORE or ~/.local/state/gmcli)."
    ),
    account: str = typer.Option("personal", "--account", help="Account label to record."),
    root: Path | None = typer.Option(None, "--root", help="Workspace root to use."),
) -> None:
    """Copy new Google Messages from gmcli's local archive. No network access."""
    paths = RecallPaths.from_root(resolve_root(root))
    try:
        result = capture_gmessages(paths, store=store or default_store(), account=account)
    except (OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if result.path is not None:
        # Journals and the address-book sync name people through the archive's database.
        sync_gmessages_entities(paths, date=result.path.parent.name)
    typer.echo(f"captured={result.captured}")
    typer.echo(f"raw={result.path or '-'}")
    typer.echo(f"cursor_before={result.cursor_before if result.cursor_before is not None else '-'}")
    typer.echo(f"cursor_after={result.cursor_after if result.cursor_after is not None else '-'}")
