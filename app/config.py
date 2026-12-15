import re
from os import getenv
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.domain import EventType

type Interval = Annotated[float, Field(gt=0, le=86400)]
type Days = Annotated[int, Field(gt=0, le=36500)]
RECIPIENT = re.compile(r"(?:-?[0-9]{1,19}|@[A-Za-z0-9_]{1,64})(?::[1-9][0-9]{0,9})?")
SECRETS_DIR = Path("/run/secrets")


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None if getenv("POWER_MONITOR_DOTENV_DISABLED") == "1" else ".env",
        env_file_encoding="utf-8",
        secrets_dir=SECRETS_DIR if SECRETS_DIR.is_dir() else None,
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )
    database_url: str = "sqlite+aiosqlite:///./data/power-monitor.db"
    sqlite_busy_timeout_ms: Annotated[int, Field(gt=0, le=60000)] = 5000

    @model_validator(mode="after")
    def validate_database(self) -> DatabaseSettings:
        self.database_path()
        return self

    def database_path(self) -> Path:
        try:
            url = make_url(self.database_url)
        except ArgumentError:
            raise ValueError("DATABASE_URL должна указывать на файл SQLite") from None
        if (
            url.drivername != "sqlite+aiosqlite"
            or not url.database
            or url.database == ":memory:"
            or url.host
            or url.username
            or url.password
            or url.port
            or url.query
        ):
            raise ValueError("DATABASE_URL должна указывать на файл SQLite через sqlite+aiosqlite")
        return Path(url.database)


class Settings(DatabaseSettings):
    app_name: str = "Power Monitor"
    app_host: str = "0.0.0.0"
    app_port: Annotated[int, Field(ge=1, le=65535)] = 8000
    app_timezone: str = "Europe/Moscow"
    debug: bool = False

    webhook_token: SecretStr
    admin_api_token: SecretStr

    telegram_enabled: bool = True
    telegram_bot_token: SecretStr | None = None
    telegram_chat_ids: str = ""
    telegram_message_thread_id: PositiveInt | None = None
    telegram_proxy_enabled: bool = True
    telegram_proxy_url: SecretStr | None = None
    telegram_connect_timeout: Interval = 5
    telegram_request_timeout: Interval = 15
    notification_max_attempts: PositiveInt = 20
    notification_retry_initial_seconds: Annotated[int, Field(gt=0, le=86400)] = 5
    notification_retry_max_seconds: Annotated[int, Field(gt=0, le=86400)] = 300
    notification_worker_interval: Interval = 2

    heartbeat_interval_seconds: Interval = 30
    device_offline_timeout_seconds: Interval = 120
    device_check_interval_seconds: Interval = 10
    notify_on_device_registration: bool = False
    notify_on_device_reboot: bool = True
    notify_on_device_offline: bool = True
    notify_on_device_online: bool = True

    telemetry_retention_days: Days = 30
    events_retention_days: Days = 365
    notifications_retention_days: Days = 30
    cleanup_interval_seconds: Interval = 3600
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    @model_validator(mode="after")
    def validate_settings(self) -> Settings:
        for token in (self.webhook_token, self.admin_api_token):
            if token.get_secret_value() in {"", "CHANGE_ME"} or any(
                not (33 <= ord(char) <= 126) for char in token.get_secret_value()
            ):
                raise ValueError("Задайте непустые ASCII-токены без пробелов для webhook и API")
        if self.webhook_token.get_secret_value() == self.admin_api_token.get_secret_value():
            raise ValueError("Для webhook и административного API нужны разные токены")
        if self.device_offline_timeout_seconds <= self.heartbeat_interval_seconds:
            raise ValueError("Порог недоступности должен превышать интервал heartbeat")
        if self.notification_retry_initial_seconds > self.notification_retry_max_seconds:
            raise ValueError("Начальный интервал повторов превышает максимальный")
        ZoneInfo(self.app_timezone)
        if self.telegram_enabled:
            bot_token = (
                self.telegram_bot_token.get_secret_value() if self.telegram_bot_token else ""
            )
            if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", bot_token) is None:
                raise ValueError("Укажите токен Telegram-бота")
            if not self.recipients():
                raise ValueError("Укажите получателей Telegram")
            self.proxy_url()
        return self

    def recipients(self) -> tuple[str, ...]:
        if not self.telegram_enabled:
            return ()
        recipients = []
        for item in self.telegram_chat_ids.split(","):
            item = item.strip()
            if not item:
                continue
            if not RECIPIENT.fullmatch(item):
                raise ValueError("TELEGRAM_CHAT_IDS должна содержать chat_id или chat_id:topic_id")
            if ":" not in item and self.telegram_message_thread_id is not None:
                item += f":{self.telegram_message_thread_id}"
            recipients.append(item)
        return tuple(dict.fromkeys(recipients))

    def proxy_url(self) -> str | None:
        if not self.telegram_proxy_enabled:
            return None
        value = self.telegram_proxy_url.get_secret_value() if self.telegram_proxy_url else ""
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL, ValueError:
            raise ValueError("Укажите корректный TELEGRAM_PROXY_URL") from None
        if url.scheme not in {"http", "https", "socks5", "socks5h"} or not url.host:
            raise ValueError("Прокси Telegram должен использовать HTTP, HTTPS или SOCKS5")
        return value

    def notification_events(self) -> set[EventType]:
        options = {
            EventType.POWER_LOST: True,
            EventType.POWER_RESTORED: True,
            EventType.DEVICE_REGISTERED: self.notify_on_device_registration,
            EventType.DEVICE_REBOOTED: self.notify_on_device_reboot,
            EventType.DEVICE_OFFLINE: self.notify_on_device_offline,
            EventType.DEVICE_ONLINE: self.notify_on_device_online,
        }
        return {kind for kind, enabled in options.items() if enabled}
