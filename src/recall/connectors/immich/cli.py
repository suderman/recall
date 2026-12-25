from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import typer
from dotenv import load_dotenv

from recall.config import resolve_root
from recall.connectors.immich.capture import capture_immich
from recall.connectors.immich.client import ImmichClient, ImmichError
from recall.connectors.immich.normalize import sync_immich_entities
from recall.photos.caption import Captioner
from recall.storage.paths import RecallPaths


def capture_immich_command(
    first: str = typer.Option(..., "--from", help="First local day (YYYY-MM-DD) taken."),
    last: str = typer.Option(..., "--to", help="Last local day (YYYY-MM-DD) taken."),
    timezone_name: str = typer.Option("America/Edmonton", "--timezone", help="Local day zone."),
    account: str = typer.Option("personal", "--account", help="Account label to record."),
    max_assets: int = typer.Option(2000, "--max-assets", help="Stop after this many assets."),
    max_seconds: float = typer.Option(600.0, "--max-seconds", help="Stop after this long."),
    root: Path | None = typer.Option(None, "--root", help="Workspace root to use."),
) -> None:
    """Read your Immich photos and videos, and describe the photos. Never writes to Immich.

    Reads IMMICH_URL and IMMICH_API_KEY from the environment or the root's .env, and
    needs a key with asset.read, asset.view and user.read. With RECALL_VISION_URL set,
    an Ollama server there describes each photo; no image is saved.
    """
    paths = RecallPaths.from_root(resolve_root(root))
    load_dotenv(paths.root / ".env")
    url, key = os.getenv("IMMICH_URL", ""), os.getenv("IMMICH_API_KEY", "")
    if not url.strip() or not key.strip():
        typer.echo("Set IMMICH_URL and IMMICH_API_KEY (root .env or environment)", err=True)
        raise typer.Exit(1)
    paths.ensure_directories()
    captioner = Captioner.from_env(max_seconds=max_seconds)
    try:
        with ImmichClient(url, key) as client:
            result = capture_immich(
                paths,
                client,
                first=first,
                last=last,
                timezone_name=timezone_name,
                account=account,
                max_assets=max_assets,
                max_seconds=max_seconds,
                captioner=captioner,
            )
    except (ImmichError, OSError, ValueError, ZoneInfoNotFoundError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        if captioner is not None:
            captioner.close()
    if result.path is not None:
        sync_immich_entities(paths, date=result.path.parent.name)
    typer.echo(f"immich_version={result.version} paging={result.paging}")
    typer.echo(f"pages={result.pages} fetched={result.fetched} captured={result.captured}")
    typer.echo(f"unchanged={result.unchanged} captioned={result.captioned}")
    typer.echo(f"caption_error={result.caption_error or '-'}")
    skipped = " ".join(f"{name}={count}" for name, count in sorted(result.skipped.items()))
    typer.echo(f"skipped={skipped or '-'}")
    typer.echo(f"truncated={result.truncated or '-'}")
    typer.echo(f"raw={result.path or '-'}")
