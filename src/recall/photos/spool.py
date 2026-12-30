"""Where the running Telegram capture leaves new photos until they are described."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from recall.storage.paths import RecallPaths

MAX_BYTES = 25 * 1024 * 1024
SPOOL_DAYS = 7


def telegram_spool(paths: RecallPaths) -> Path:
    return paths.root / "data" / "spool" / "telegram-photos"


def spooled_photo(spool: Path, chat_id: Any, message_id: Any) -> Path:
    return spool / f"{int(chat_id)}_{int(message_id)}"
