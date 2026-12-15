from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    base_url: str = "http://localhost:18090"
    app_secret_key: str = "dev-insecure-secret-key-change-in-production"
    admin_username: str = "admin"
    admin_password: str = "changeme"
    admin_master_token: str = ""

    data_dir: str = "./data"
    max_file_size_mb: int = 10
    max_message_chars: int = 200_000
    rate_limit_per_min: int = 30

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_notify_new_messages: bool = False
    telegram_msg_throttle_sec: int = 60

    auto_archive_days: int = 0
    file_ttl_days: int = 0

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def db_path(self) -> Path:
        return self.data_path / "omnimesh.sqlite"

    @property
    def files_dir(self) -> Path:
        return self.data_path / "files"

    @property
    def shares_dir(self) -> Path:
        return self.data_path / "shares"

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def clean_base_url(self) -> str:
        return self.base_url.rstrip("/")

    @property
    def cookie_secure(self) -> bool:
        return self.clean_base_url.lower().startswith("https://")


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def set_settings(new_settings: Settings) -> Settings:
    global _settings
    _settings = new_settings
    return _settings


def reload_settings() -> Settings:
    global _settings
    _settings = Settings()
    return _settings
