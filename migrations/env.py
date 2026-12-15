import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from app.config import DatabaseSettings
from app.infrastructure.schema import UTCDateTime, metadata
from app.infrastructure.sqlite import build_engine, enable_wal


def render_item(kind: str, item: object, autogen_context: object) -> str | bool:
    if kind == "type" and isinstance(item, UTCDateTime):
        return "sa.DateTime()"
    return False


def migrate(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=metadata,
        render_as_batch=True,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


async def online(settings: DatabaseSettings) -> None:
    settings.database_path().parent.mkdir(parents=True, exist_ok=True)
    engine = build_engine(settings.database_url, settings.sqlite_busy_timeout_ms)
    try:
        await enable_wal(engine)
        async with engine.begin() as conn:
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            await conn.run_sync(migrate)
    finally:
        await engine.dispose()


settings = DatabaseSettings()
if context.is_offline_mode():
    context.configure(
        url=settings.database_url,
        target_metadata=metadata,
        literal_binds=True,
        render_as_batch=True,
        transactional_ddl=True,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online(settings))
