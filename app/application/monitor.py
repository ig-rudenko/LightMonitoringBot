import logging
from collections.abc import Sequence, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.application.ports import MonitorStore, MonitorTransaction
from app.domain import Device, Event, EventType, Reading, observe, offline

logger = logging.getLogger(__name__)

TITLES = {
    EventType.DEVICE_REGISTERED: "⚪ УСТРОЙСТВО ЗАРЕГИСТРИРОВАНО",
    EventType.POWER_LOST: "🔴 ОТКЛЮЧЕНИЕ ЭЛЕКТРОПИТАНИЯ",
    EventType.POWER_RESTORED: "🟢 ЭЛЕКТРОПИТАНИЕ ВОССТАНОВЛЕНО",
    EventType.DEVICE_OFFLINE: "🟠 УСТРОЙСТВО НЕДОСТУПНО",
    EventType.DEVICE_ONLINE: "🔵 СВЯЗЬ ВОССТАНОВЛЕНА",
    EventType.DEVICE_REBOOTED: "🔄 ВОЗМОЖНАЯ ПЕРЕЗАГРУЗКА УСТРОЙСТВА",
}


def format_duration(value: int) -> str:
    minutes, seconds_left = divmod(value, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    units = ((days, "дн."), (hours, "ч."), (minutes, "мин."))
    return " ".join(
        [*(f"{count} {label}" for count, label in units if count), f"{seconds_left} сек."]
    )


def format_message(device: Device, event: Event, now: datetime, zone: ZoneInfo) -> str:
    def local(value: datetime) -> str:
        return value.astimezone(zone).strftime("%d.%m.%Y %H:%M:%S %Z")

    lines = [f"<b>{TITLES[event.event_type]}</b>", f"🖥 Устройство: {escape(device.name)}"]
    if device.display_name:
        lines.append(f"📍 Объект: {escape(device.display_name)}")
    if event.event_type == EventType.DEVICE_OFFLINE:
        last_seen = datetime.fromisoformat(str(event.details["last_seen_at"]))
        lines.append(f"🕒 Последний heartbeat: {local(last_seen)}")
        lines.append(f"⚠️ Порог недоступности: {event.details['timeout_seconds']} сек.")
    else:
        power = "присутствует" if device.mains_power else "отсутствует"
        lines.append(f"⚡ Электропитание: {power}")
        if not device.mains_power:
            lines.append("🔋 Источник питания: аккумулятор")
    lines.append(f"🕒 Время: {local(now)}")
    if "duration_seconds" in event.details:
        label = "отключения" if event.event_type == EventType.POWER_RESTORED else "недоступности"
        duration = format_duration(int(event.details["duration_seconds"]))
        lines.append(f"⏱ Продолжительность {label}: {duration}")
    if event.details.get("is_approximate"):
        lines.append("⚠️ Время изменения питания определено приблизительно.")
    return "\n".join(lines)


@dataclass(frozen=True)
class Received:
    device: str
    state_changed: bool
    notification_queued: bool


class Monitor:
    def __init__(
        self,
        store: MonitorStore,
        timeout: timedelta,
        zone: ZoneInfo,
        recipients: Sequence[str],
        notify: Set[EventType],
    ) -> None:
        self.store = store
        self.timeout = timeout
        self.zone = zone
        self.recipients = recipients
        self.notify = notify

    async def receive(self, reading: Reading, now: datetime) -> Received:
        queued = 0
        async with self.store.transaction() as tx:
            previous = await tx.find_device(reading.device)
            observation = observe(previous, reading, now, self.timeout)
            device = (
                previous
                if observation.device is previous
                else await tx.save_device(observation.device)
            )
            await tx.record_reading(device.id, reading, now)
            for event in observation.events:
                if event.event_type == EventType.POWER_LOST:
                    await tx.start_outage(device.id, now, observation.approximate)
                    event.details["is_approximate"] = observation.approximate
                elif event.event_type == EventType.POWER_RESTORED:
                    closed = await tx.end_outage(device.id, now, observation.approximate)
                    if closed is not None:
                        duration, approximate = closed
                        event.details["duration_seconds"] = duration
                        event.details["is_approximate"] = approximate
                queued += await self._record(tx, device, event, now)

        logger.info("Вебхук сохранён", extra={"device": reading.device, "queued": queued})
        self._log_events(device, observation.events)
        return Received(reading.device, observation.state_changed, bool(queued))

    async def check_availability(self, now: datetime) -> int:
        changes: list[tuple[Device, Event, int]] = []
        async with self.store.transaction() as tx:
            for previous in await tx.overdue_devices(now - self.timeout):
                device, event = offline(previous, self.timeout, now)
                await tx.save_device(device)
                queued = await self._record(tx, device, event, now)
                changes.append((device, event, queued))
        for device, event, queued in changes:
            self._log_events(device, [event])
            if queued:
                logger.info("Уведомления поставлены в очередь", extra={"queued": queued})
        return len(changes)

    async def _record(
        self, tx: MonitorTransaction, device: Device, event: Event, now: datetime
    ) -> int:
        event_id = await tx.record_event(device.id, event, now)
        if event.event_type not in self.notify or not self.recipients:
            return 0
        message = format_message(device, event, now, self.zone)
        for recipient in self.recipients:
            await tx.enqueue(event_id, device.id, recipient, message, now)
        return len(self.recipients)

    @staticmethod
    def _log_events(device: Device, events: Sequence[Event]) -> None:
        for event in events:
            logger.info(
                "Событие мониторинга сохранено",
                extra={"device": device.name, "event_type": event.event_type},
            )
