import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api import routes
from app.application.monitor import Monitor
from app.application.notifications import NotificationWorker
from app.config import Settings
from app.infrastructure.sqlite import SQLiteStore, build_engine, enable_wal
from app.infrastructure.telegram import Telegram
from app.logging_setup import configure_logging

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(UTC)


class ReceivedAt:
    def __init__(self, app: ASGIApp, clock: Callable[[], datetime]) -> None:
        self.app = app
        self.clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["received_at"] = self.clock()
        await self.app(scope, receive, send)


async def periodic(
    name: str, stop: asyncio.Event, interval: float, action: Callable[[], Awaitable[object]]
) -> None:
    while not stop.is_set():
        try:
            await action()
        except Exception as exc:
            logger.error(
                "Ошибка фоновой задачи", extra={"worker": name, "reason": type(exc).__name__}
            )
        try:
            await asyncio.wait_for(stop.wait(), interval)
        except TimeoutError:
            continue


def create_app(
    settings: Settings | None = None,
    *,
    clock: Callable[[], datetime] = utc_now,
    telegram_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    config = settings or Settings()
    engine = build_engine(config.database_url, config.sqlite_busy_timeout_ms)
    store = SQLiteStore(engine)
    monitor = Monitor(
        store,
        timedelta(seconds=config.device_offline_timeout_seconds),
        ZoneInfo(config.app_timezone),
        config.recipients(),
        config.notification_events(),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_logging(config.log_level, config.log_format)
        config.database_path().parent.mkdir(parents=True, exist_ok=True)
        async with AsyncExitStack() as stack:
            stack.push_async_callback(engine.dispose)
            await enable_wal(engine)
            stop = asyncio.Event()

            async def check() -> None:
                await monitor.check_availability(clock())

            async def cleanup() -> None:
                now = clock()
                removed = await store.cleanup(
                    now - timedelta(days=config.telemetry_retention_days),
                    now - timedelta(days=config.events_retention_days),
                    now - timedelta(days=config.notifications_retention_days),
                )
                logger.info("Выполнена очистка исторических данных", extra={"removed": removed})

            tasks = [
                asyncio.create_task(
                    periodic("availability", stop, config.device_check_interval_seconds, check)
                ),
                asyncio.create_task(
                    periodic("cleanup", stop, config.cleanup_interval_seconds, cleanup)
                ),
            ]
            try:
                if config.telegram_enabled and config.telegram_bot_token is not None:
                    client = await stack.enter_async_context(
                        httpx.AsyncClient(
                            timeout=httpx.Timeout(
                                config.telegram_request_timeout,
                                connect=config.telegram_connect_timeout,
                            ),
                            proxy=config.proxy_url() if telegram_transport is None else None,
                            transport=telegram_transport,
                            trust_env=False,
                        )
                    )
                    sender = Telegram(
                        client,
                        config.telegram_bot_token.get_secret_value(),
                        config.telegram_request_timeout,
                    )
                    worker = NotificationWorker(
                        store,
                        sender,
                        clock,
                        timedelta(
                            seconds=config.telegram_request_timeout
                            + 2 * config.sqlite_busy_timeout_ms / 1000
                            + 10
                        ),
                        config.notification_max_attempts,
                        config.notification_retry_initial_seconds,
                        config.notification_retry_max_seconds,
                    )

                    async def deliver() -> None:
                        while not stop.is_set() and await worker.send_one():
                            pass

                    tasks.append(
                        asyncio.create_task(
                            periodic(
                                "notifications",
                                stop,
                                config.notification_worker_interval,
                                deliver,
                            )
                        )
                    )
                yield
            finally:
                stop.set()
                _, pending = await asyncio.wait(tasks, timeout=20)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(
        title=config.app_name,
        lifespan=lifespan,
        docs_url="/docs" if config.debug else None,
        redoc_url=None,
        openapi_url="/openapi.json" if config.debug else None,
        redirect_slashes=False,
    )
    app.add_middleware(ReceivedAt, clock=clock)
    app.include_router(routes(config, monitor, store))

    @app.exception_handler(SQLAlchemyError)
    async def storage_error(_: Request, exc: Exception) -> JSONResponse:
        logger.error("Операция SQLite завершилась ошибкой", extra={"reason": type(exc).__name__})
        return JSONResponse({"detail": "Хранилище временно недоступно"}, status_code=503)

    return app


if __name__ == "__main__":
    settings = Settings()
    configure_logging(settings.log_level, settings.log_format)
    uvicorn.run(
        create_app(settings),
        host=settings.app_host,
        port=settings.app_port,
        workers=1,
        access_log=False,
        log_config=None,
        server_header=False,
        timeout_graceful_shutdown=8,
    )
