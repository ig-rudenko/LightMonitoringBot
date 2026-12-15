import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.infrastructure.sqlite import SQLiteStore, build_engine
from app.main import create_app

WEBHOOK = {"Authorization": "Bearer webhook-test-key"}
ADMIN = {"Authorization": "Bearer admin-test-key"}


@dataclass
class Clock:
    now: datetime = datetime(2026, 12, 15, 7, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def reading(name: str = "power-monitor", power: bool = True, uptime: int = 3600) -> dict:
    return {
        "device": name,
        "mains_power": power,
        "status": "power_ok" if power else "power_lost",
        "source": "mains" if power else "battery",
        "uptime_seconds": uptime,
    }


@pytest.fixture(scope="session")
def migrated_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("migration") / "template.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=os.environ
        | {
            "DATABASE_URL": f"sqlite+aiosqlite:///{path.as_posix()}",
            "PYTHONUTF8": "1",
        },
    )
    return path


@pytest.fixture
def settings(tmp_path: Path, migrated_db: Path) -> Settings:
    path = tmp_path / "state.db"
    shutil.copyfile(migrated_db, path)
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{path.as_posix()}",
        webhook_token="webhook-test-key",
        admin_api_token="admin-test-key",
        debug=True,
        telegram_enabled=True,
        telegram_bot_token="123:token",
        telegram_chat_ids="-10001:42",
        telegram_proxy_enabled=False,
        notification_worker_interval=3600,
        cleanup_interval_seconds=3600,
        device_check_interval_seconds=3600,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def store(settings: Settings):
    engine = build_engine(settings.database_url, settings.sqlite_busy_timeout_ms)
    try:
        yield SQLiteStore(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def client(settings: Settings, clock: Clock):
    telegram = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    app = create_app(settings, clock=clock, telegram_transport=telegram)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client
