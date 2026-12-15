import asyncio
import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Row, event, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.application.ports import History, Notification, Page
from app.domain import Availability, Device, Event, Power, Reading, seconds
from app.infrastructure.schema import devices, events, metadata, outages, outbox, telemetry

BATCH_SIZE = 200
HISTORY_TABLES = {
    History.TELEMETRY: (telemetry, telemetry.c.received_at),
    History.EVENTS: (events, events.c.created_at),
    History.OUTAGES: (outages, outages.c.started_at),
}


def build_engine(url: str, busy_timeout: int) -> AsyncEngine:
    engine = create_async_engine(
        url, hide_parameters=True, connect_args={"autocommit": sqlite3.LEGACY_TRANSACTION_CONTROL}
    )

    @event.listens_for(engine.sync_engine, "connect")
    def configure(connection: Any, _record: object) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={busy_timeout:d}")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return engine


async def enable_wal(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        mode = (await conn.exec_driver_sql("PRAGMA journal_mode=WAL")).scalar_one()
        if mode != "wal":
            raise RuntimeError("SQLite не смог включить режим WAL")


def to_device(row: Row[Any]) -> Device:
    values = dict(row._mapping)
    values["power_status"] = Power(values["power_status"])
    values["availability_status"] = Availability(values["availability_status"])
    return Device(**values)


class SQLiteTransaction:
    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn

    async def find_device(self, name: str) -> Device | None:
        row = (await self.conn.execute(select(devices).where(devices.c.name == name))).first()
        return to_device(row) if row is not None else None

    async def save_device(self, device: Device) -> Device:
        values = asdict(device)
        values.pop("id")
        if device.id:
            await self.conn.execute(
                devices.update().where(devices.c.id == device.id).values(values)
            )
            return device
        result = await self.conn.execute(devices.insert().values(values).returning(devices.c.id))
        return replace(device, id=result.scalar_one())

    async def overdue_devices(self, cutoff: datetime) -> Sequence[Device]:
        rows = await self.conn.execute(
            select(devices)
            .where(
                devices.c.availability_status == Availability.ONLINE,
                devices.c.last_seen_at < cutoff,
            )
            .order_by(devices.c.last_seen_at, devices.c.id)
            .limit(BATCH_SIZE)
        )
        return [to_device(row) for row in rows]

    async def record_reading(self, device_id: int, reading: Reading, now: datetime) -> None:
        await self.conn.execute(
            telemetry.insert().values(
                device_id=device_id,
                mains_power=reading.mains_power,
                status=reading.status,
                source=reading.source,
                uptime_seconds=reading.uptime_seconds,
                received_at=now,
            )
        )

    async def start_outage(self, device_id: int, now: datetime, approximate: bool) -> None:
        await self.conn.execute(
            outages.insert().values(
                device_id=device_id,
                started_at=now,
                created_at=now,
                is_approximate=approximate,
            )
        )

    async def end_outage(
        self, device_id: int, now: datetime, approximate: bool
    ) -> tuple[int, bool] | None:
        row = (
            await self.conn.execute(
                select(outages).where(
                    outages.c.device_id == device_id, outages.c.ended_at.is_(None)
                )
            )
        ).one_or_none()
        if row is None:
            return None
        duration = seconds(now - row.started_at)
        approximate = approximate or row.is_approximate
        await self.conn.execute(
            outages.update()
            .where(outages.c.id == row.id)
            .values(
                ended_at=now,
                duration_seconds=duration,
                is_approximate=approximate,
            )
        )
        return duration, approximate

    async def record_event(self, device_id: int, event: Event, now: datetime) -> int:
        result = await self.conn.execute(
            events.insert()
            .values(
                device_id=device_id,
                **asdict(event),
                created_at=now,
            )
            .returning(events.c.id)
        )
        return result.scalar_one()

    async def enqueue(
        self, event_id: int, device_id: int, recipient: str, message: str, now: datetime
    ) -> None:
        await self.conn.execute(
            outbox.insert().values(
                event_id=event_id,
                device_id=device_id,
                channel="telegram",
                recipient=recipient,
                message=message,
                status="PENDING",
                attempts=0,
                next_attempt_at=now,
                created_at=now,
            )
        )


class SQLiteStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[AsyncConnection]:
        async with self.engine.begin() as conn:
            # Резервируем запись до чтения предыдущего состояния.
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SQLiteTransaction]:
        async with self._write() as conn:
            yield SQLiteTransaction(conn)

    async def ready(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                tables = await conn.scalars(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
                return set(metadata.tables) <= set(tables)
        except SQLAlchemyError:
            return False

    async def list_devices(self, limit: int, offset: int) -> Sequence[Device]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(devices).order_by(devices.c.id).limit(limit).offset(offset)
            )
            return [to_device(row) for row in rows]

    async def get_device(self, identifier: str) -> Device | None:
        async with self.engine.connect() as conn:
            tx = SQLiteTransaction(conn)
            device = await tx.find_device(identifier)
            if device is not None or not (
                identifier.isascii() and identifier.isdecimal() and len(identifier) <= 19
            ):
                return device
            identifier_as_int = int(identifier)
            if identifier_as_int >= 2**63:
                return None
            row = (
                await conn.execute(select(devices).where(devices.c.id == identifier_as_int))
            ).first()
            return to_device(row) if row is not None else None

    async def history(
        self, device_id: int, kind: History, page: Page
    ) -> Sequence[Mapping[str, object]]:
        table, timestamp = HISTORY_TABLES[kind]
        query = select(table).where(table.c.device_id == device_id)
        if page.start is not None:
            query = query.where(timestamp >= page.start)
        if page.end is not None:
            query = query.where(timestamp <= page.end)
        order = (timestamp, table.c.id) if page.ascending else (timestamp.desc(), table.c.id.desc())
        async with self.engine.connect() as conn:
            rows = await conn.execute(query.order_by(*order).limit(page.limit).offset(page.offset))
            return [dict(row._mapping) for row in rows]

    async def claim(
        self, now: datetime, lease: timedelta, max_attempts: int
    ) -> Notification | None:
        expired = (
            select(outbox.c.id)
            .where(
                outbox.c.status.in_(("PENDING", "PROCESSING")),
                outbox.c.next_attempt_at <= now,
                outbox.c.attempts >= max_attempts,
            )
            .order_by(outbox.c.next_attempt_at, outbox.c.id)
            .limit(BATCH_SIZE)
        )
        candidate = (
            select(outbox.c.id)
            .where(
                outbox.c.status.in_(("PENDING", "PROCESSING")),
                outbox.c.next_attempt_at <= now,
                outbox.c.attempts < max_attempts,
            )
            .order_by(outbox.c.next_attempt_at, outbox.c.id)
            .limit(1)
        )
        async with self._write() as conn:
            await conn.execute(
                outbox.update()
                .where(outbox.c.id.in_(expired))
                .values(
                    status="FAILED",
                    last_error="expired_last_attempt",
                    next_attempt_at=None,
                )
            )
            row = (
                await conn.execute(
                    outbox.update()
                    .where(
                        outbox.c.id == candidate.scalar_subquery(),
                    )
                    .values(
                        status="PROCESSING",
                        attempts=outbox.c.attempts + 1,
                        next_attempt_at=now + lease,
                    )
                    .returning(outbox.c.id, outbox.c.attempts, outbox.c.recipient, outbox.c.message)
                )
            ).first()
            return Notification(*row) if row is not None else None

    async def finish(
        self,
        notification: Notification,
        now: datetime,
        error: str | None,
        retry_at: datetime | None,
    ) -> None:
        status = "SENT" if error is None else ("PENDING" if retry_at is not None else "FAILED")
        async with self._write() as conn:
            await conn.execute(
                outbox.update()
                .where(
                    outbox.c.id == notification.id,
                    outbox.c.status == "PROCESSING",
                    outbox.c.attempts == notification.attempts,
                )
                .values(
                    status=status,
                    sent_at=now if error is None else None,
                    last_error=error,
                    next_attempt_at=retry_at,
                )
            )

    async def cleanup(
        self, telemetry_before: datetime, events_before: datetime, sent_before: datetime
    ) -> dict[str, int]:
        targets = (
            (telemetry, telemetry.c.received_at, telemetry_before, ()),
            (events, events.c.created_at, events_before, ()),
            (outbox, outbox.c.sent_at, sent_before, (outbox.c.status == "SENT",)),
        )
        removed: dict[str, int] = {}
        for table, timestamp, cutoff, filters in targets:
            ids = select(table.c.id).where(timestamp < cutoff, *filters).order_by(timestamp)
            removed[table.name] = 0
            while True:
                async with self._write() as conn:
                    condition: ColumnElement[bool] = table.c.id.in_(ids.limit(BATCH_SIZE))
                    result = await conn.execute(table.delete().where(condition))
                    count = result.rowcount
                removed[table.name] += count
                if count < BATCH_SIZE:
                    break
                await asyncio.sleep(0)
        async with self.engine.connect() as conn:
            await conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
        return removed
