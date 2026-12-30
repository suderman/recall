from __future__ import annotations

import os
from pathlib import Path

import httpx
import typer
from dotenv import load_dotenv

from recall.config import resolve_root
from recall.connectors.bluebubbles.config import load_bluebubbles_config
from recall.connectors.immich.client import ImmichClient, ImmichError
from recall.connectors.message_photos.capture import capture_message_photos
from recall.normalize.rebuild import date_range
from recall.photos.caption import Captioner
from recall.photos.faces import FaceModel, FaceNamer
from recall.storage.paths import RecallPaths


def capture_message_photos_command(
    first: str = typer.Option(..., "--from", help="First message day (YYYY-MM-DD)."),
    last: str = typer.Option(..., "--to", help="Last message day (YYYY-MM-DD)."),
    messages: Path = typer.Option(..., "--messages", help="BlueBubbles replay root to read."),
    config_root: Path = typer.Option(..., "--bluebubbles-root", help="Root with bluebubbles.toml."),
    telegram: Path | None = typer.Option(
        None, "--telegram", help="Telegram replay root, to read its photos as well."
    ),
    max_images: int = typer.Option(200, "--max-images", help="Stop after fetching this many."),
    max_seconds: float = typer.Option(600.0, "--max-seconds", help="Stop after this long."),
    root: Path | None = typer.Option(None, "--root", help="Workspace root to use."),
) -> None:
    """Describe the photos in chat messages with a local model. Keeps no image.

    Needs RECALL_VISION_URL and the BlueBubbles password. With an Immich key it also
    names people in photos that are already in your library, and with RECALL_FACES_URL and
    `recall faces index` those whose faces are named there.
    """
    paths = RecallPaths.from_root(resolve_root(root))
    load_dotenv(paths.root / ".env")
    config = load_bluebubbles_config(RecallPaths.from_root(config_root.expanduser().resolve()))
    password = os.getenv(config.password_env_var, "")
    captioner = (
        Captioner.from_env(max_seconds=max_seconds) if config.server_url and password else None
    )
    if captioner is None:
        typer.echo(
            f"Set server_url in bluebubbles.toml, {config.password_env_var} and RECALL_VISION_URL",
            err=True,
        )
        raise typer.Exit(1)
    url, key = os.getenv("IMMICH_URL", ""), os.getenv("IMMICH_API_KEY", "")
    model = FaceModel.from_env()
    try:
        with httpx.Client(timeout=60.0) as client:
            immich = ImmichClient(url, key) if url.strip() and key.strip() else None
            try:
                result = capture_message_photos(
                    paths,
                    RecallPaths.from_root(messages.expanduser().resolve()),
                    client,
                    server_url=config.server_url,
                    password=password,
                    days=date_range(first, last),
                    captioner=captioner,
                    immich=immich,
                    faces=FaceNamer(paths, model) if model else None,
                    telegram=RecallPaths.from_root(telegram.expanduser().resolve())
                    if telegram
                    else None,
                    max_images=max_images,
                    max_seconds=max_seconds,
                )
            finally:
                if immich is not None:
                    immich.close()
    except (ImmichError, OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        captioner.close()
        if model is not None:
            model.close()
    counts = " ".join(f"{name}={count}" for name, count in sorted(result.counts.items()))
    typer.echo(f"message_photos {counts or 'none'}")
    typer.echo(f"caption_error={result.caption_error or '-'}")
    typer.echo(f"library_error={result.library_error or '-'}")
    typer.echo(f"faces_error={result.faces_error or '-'}")
    typer.echo(f"truncated={result.truncated or '-'}")
    typer.echo(f"raw={result.path}")
