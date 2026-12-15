from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from app.domain import Device, Event, Reading


class History(StrEnum):
    TELEMETRY = "telemetry"
    EVENTS = "events"
    OUTAGES = "outages"


@dataclass(frozen=True)
class Page:
    limit: int
    offset: int
    ascending: bool
    start: datetime | None
    end: datetime | None


@dataclass(frozen=True)
class Notification:
    id: int
    attempts: int
    recipient: str
    message: str


class MonitorTransaction(Protocol):
    async def find_device(self, name: str) -> Device | None: ...
    async def save_device(self, device: Device) -> Device: ...
    async def overdue_devices(self, cutoff: datetime) -> Sequence[Device]: ...
    async def record_reading(self, device_id: int, reading: Reading, now: datetime) -> None: ...
    async def start_outage(self, device_id: int, now: datetime, approximate: bool) -> None: ...
    async def end_outage(
        self, device_id: int, now: datetime, approximate: bool
    ) -> tuple[int, bool] | None: ...
    async def record_event(self, device_id: int, event: Event, now: datetime) -> int: ...
    async def enqueue(
        self, event_id: int, device_id: int, recipient: str, message: str, now: datetime
    ) -> None: ...


class MonitorStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[MonitorTransaction]: ...


class DeviceQueries(Protocol):
    async def list_devices(self, limit: int, offset: int) -> Sequence[Device]: ...
    async def get_device(self, identifier: str) -> Device | None: ...
    async def history(
        self, device_id: int, kind: History, page: Page
    ) -> Sequence[Mapping[str, object]]: ...
    async def ready(self) -> bool: ...


class NotificationStore(Protocol):
    async def claim(
        self, now: datetime, lease: timedelta, max_attempts: int
    ) -> Notification | None: ...
    async def finish(
        self,
        notification: Notification,
        now: datetime,
        error: str | None,
        retry_at: datetime | None,
    ) -> None: ...


@dataclass(frozen=True)
class Delivery:
    error: str | None = None
    retryable: bool = False
    retry_after: int = 0


class NotificationSender(Protocol):
    async def send(self, recipient: str, message: str) -> Delivery: ...
