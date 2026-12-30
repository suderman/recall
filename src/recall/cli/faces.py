from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import typer
from dotenv import load_dotenv
from PIL import Image

from recall.config import resolve_root
from recall.connectors.immich.client import ImmichClient, ImmichError
from recall.photos.faces import FaceError, FaceModel, FaceNamer, build_index
from recall.photos.spool import MAX_BYTES
from recall.storage.paths import RecallPaths


def _open(root: Path | None) -> tuple[RecallPaths, FaceModel]:
    paths = RecallPaths.from_root(resolve_root(root))
    load_dotenv(paths.root / ".env")
    model = FaceModel.from_env()
    if model is None:
        typer.echo("Set RECALL_FACES_URL to Immich's machine learning server", err=True)
        raise typer.Exit(1)
    return paths, model


def index_command(
    max_seconds: float = typer.Option(600.0, "--max-seconds", help="Stop after this long."),
    root: Path | None = typer.Option(None, "--root", help="Workspace root to use."),
) -> None:
    """Learn the faces of the people named in your Immich library. Changes nothing there."""
    paths, model = _open(root)
    try:
        with ImmichClient(os.getenv("IMMICH_URL", ""), os.getenv("IMMICH_API_KEY", "")) as client:
            counts = build_index(paths, client, model, max_seconds=max_seconds)
    except (FaceError, ImmichError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        model.close()
    typer.echo("faces " + " ".join(f"{name}={count}" for name, count in sorted(counts.items())))


def name_command(
    picture: str = typer.Argument("-", help="A picture, or - to read one from stdin."),
    root: Path | None = typer.Option(None, "--root", help="Workspace root to use."),
) -> None:
    """Print who is in a picture as JSON: names, and how many faces have none."""
    paths, model = _open(root)
    try:
        if picture == "-":
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
        else:
            data = Path(picture).read_bytes()
        if len(data) > MAX_BYTES:
            raise ValueError("The picture is too large")
        namer = FaceNamer(paths, model)
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            found = namer.find(image)
        if found is None:
            raise ValueError(namer.error)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        # An error about the picture itself can quote what it is.
        known = isinstance(exc, ValueError) and exc.args and isinstance(exc.args[0], str)
        typer.echo(exc.args[0] if known else "Unreadable picture", err=True)
        raise typer.Exit(1) from exc
    finally:
        model.close()
    typer.echo(json.dumps({"names": found["people"], "unknown": found["unknown"]}))
