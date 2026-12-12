from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from recall.storage.paths import RecallPaths


@dataclass(frozen=True, slots=True)
class TelegramSourceConfig:
    account: str = "personal"
    api_id_env_var: str = "TELEGRAM_API_ID"
    api_hash_env_var: str = "TELEGRAM_API_HASH"
    phone_number_env_var: str = "TELEGRAM_PHONE_NUMBER"
    code_env_var: str = "TELEGRAM_AUTH_CODE"
    password_env_var: str = "TELEGRAM_AUTH_PASSWORD"
    tdlib_library_env_var: str = "TELEGRAM_TDLIB_LIBRARY_PATH"
    tdlib_state_dir: str = "data/state/telegram/tdlib"
    tdlib_library_path: str | None = None
    tdlib_log_verbosity_level: int = 0
    allowed_supergroup_chat_ids: tuple[int, ...] = ()


def is_allowed_telegram_chat(
    chat: dict[str, Any] | None,
    *,
    allowed_supergroup_chat_ids: tuple[int, ...] | set[int] = (),
    chat_id: int | None = None,
) -> bool:
    """Allow private DMs and basic groups; deny supergroups/channels unless whitelisted."""
    if not isinstance(chat, dict):
        return True
    chat_type = chat.get("type")
    type_name = str(chat_type.get("@type") or "") if isinstance(chat_type, dict) else ""
    if type_name == "chatTypeSupergroup":
        resolved_id = chat.get("id") if chat.get("id") is not None else chat_id
        return resolved_id is not None and int(resolved_id) in allowed_supergroup_chat_ids
    return True


def resolve_tdlib_state_dir(paths: RecallPaths, state_dir: str) -> Path:
    candidate = Path(state_dir).expanduser()
    if candidate.is_absolute():
        return candidate
    return paths.root / candidate


def read_config_env(env_var: str) -> str | None:
    value = os.getenv(env_var)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def telegram_config_path(paths: RecallPaths) -> Path:
    return paths.sources_config / "telegram.toml"


def load_telegram_config(paths: RecallPaths) -> TelegramSourceConfig:
    config_path = telegram_config_path(paths)
    if not config_path.exists():
        return TelegramSourceConfig()

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    return TelegramSourceConfig(
        account=str(data.get("account", "personal")),
        api_id_env_var=str(data.get("api_id_env_var", "TELEGRAM_API_ID")),
        api_hash_env_var=str(data.get("api_hash_env_var", "TELEGRAM_API_HASH")),
        phone_number_env_var=str(data.get("phone_number_env_var", "TELEGRAM_PHONE_NUMBER")),
        code_env_var=str(data.get("code_env_var", "TELEGRAM_AUTH_CODE")),
        password_env_var=str(data.get("password_env_var", "TELEGRAM_AUTH_PASSWORD")),
        tdlib_library_env_var=str(data.get("tdlib_library_env_var", "TELEGRAM_TDLIB_LIBRARY_PATH")),
        tdlib_state_dir=str(data.get("tdlib_state_dir", "data/state/telegram/tdlib")),
        tdlib_library_path=(
            str(data.get("tdlib_library_path"))
            if data.get("tdlib_library_path")
            else read_config_env(
                str(data.get("tdlib_library_env_var", "TELEGRAM_TDLIB_LIBRARY_PATH"))
            )
        ),
        tdlib_log_verbosity_level=int(data.get("tdlib_log_verbosity_level", 0)),
        allowed_supergroup_chat_ids=tuple(
            int(chat_id) for chat_id in (data.get("allowed_supergroup_chat_ids") or [])
        ),
    )
