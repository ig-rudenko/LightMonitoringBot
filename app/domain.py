from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum

UPTIME_MAX = 2**32 - 1


class Power(StrEnum):
    UNKNOWN = "UNKNOWN"
    POWER_OK = "POWER_OK"
    POWER_LOST = "POWER_LOST"


class Availability(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"


class EventType(StrEnum):
    DEVICE_REGISTERED = "DEVICE_REGISTERED"
    POWER_LOST = "POWER_LOST"
    POWER_RESTORED = "POWER_RESTORED"
    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    DEVICE_ONLINE = "DEVICE_ONLINE"
    DEVICE_REBOOTED = "DEVICE_REBOOTED"


type Details = dict[str, str | int | bool]


@dataclass(frozen=True)
class Reading:
    device: str
    mains_power: bool
    status: str
    source: str
    uptime_seconds: int

    @property
    def power(self) -> Power:
        return Power.POWER_OK if self.mains_power else Power.POWER_LOST


@dataclass(frozen=True)
class Device:
    name: str
    mains_power: bool
    power_status: Power
    availability_status: Availability
    power_source: str
    uptime_seconds: int
    first_seen_at: datetime
    last_seen_at: datetime
    last_state_change_at: datetime
    last_availability_change_at: datetime
    created_at: datetime
    updated_at: datetime
    id: int = 0
    display_name: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class Event:
    event_type: EventType
    previous_state: str | None
    current_state: str
    details: Details = field(default_factory=dict)


@dataclass(frozen=True)
class Observation:
    device: Device
    events: list[Event]
    state_changed: bool
    approximate: bool


def seconds(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds()))


def offline(device: Device, timeout: timedelta, now: datetime) -> tuple[Device, Event]:
    threshold = device.last_seen_at + timeout
    changed = replace(
        device,
        availability_status=Availability.OFFLINE,
        last_availability_change_at=threshold,
        updated_at=now,
    )
    event = Event(
        EventType.DEVICE_OFFLINE,
        Availability.ONLINE,
        Availability.OFFLINE,
        {"last_seen_at": device.last_seen_at.isoformat(), "timeout_seconds": seconds(timeout)},
    )
    return changed, event


def observe(
    previous: Device | None, reading: Reading, received: datetime, timeout: timedelta
) -> Observation:
    events: list[Event] = []
    if previous is None:
        device = Device(
            name=reading.device,
            mains_power=reading.mains_power,
            power_status=reading.power,
            availability_status=Availability.ONLINE,
            power_source=reading.source,
            uptime_seconds=reading.uptime_seconds,
            first_seen_at=received,
            last_seen_at=received,
            last_state_change_at=received,
            last_availability_change_at=received,
            created_at=received,
            updated_at=received,
        )
        events.append(Event(EventType.DEVICE_REGISTERED, None, Availability.ONLINE))
        if reading.power == Power.POWER_LOST:
            events.append(Event(EventType.POWER_LOST, Power.UNKNOWN, reading.power))
        return Observation(device, events, True, reading.power == Power.POWER_LOST)

    if received < previous.last_seen_at:
        return Observation(previous, events, False, False)

    elapsed = received - previous.last_seen_at
    if previous.availability_status == Availability.ONLINE and elapsed > timeout:
        previous, event = offline(previous, timeout, received)
        events.append(event)

    was_offline = previous.availability_status == Availability.OFFLINE
    if was_offline:
        events.append(
            Event(
                EventType.DEVICE_ONLINE,
                Availability.OFFLINE,
                Availability.ONLINE,
                {"duration_seconds": seconds(received - previous.last_availability_change_at)},
            )
        )

    state_changed = reading.power != previous.power_status
    if state_changed:
        kind = EventType.POWER_RESTORED if reading.mains_power else EventType.POWER_LOST
        events.append(Event(kind, previous.power_status, reading.power))

    if reading.uptime_seconds < previous.uptime_seconds:
        extended = UPTIME_MAX + 1 - previous.uptime_seconds + reading.uptime_seconds
        near_wrap = previous.uptime_seconds >= UPTIME_MAX - 86400
        if not (near_wrap and extended <= seconds(elapsed) + 2):
            events.append(
                Event(
                    EventType.DEVICE_REBOOTED,
                    str(previous.uptime_seconds),
                    str(reading.uptime_seconds),
                )
            )

    device = replace(
        previous,
        mains_power=reading.mains_power,
        power_status=reading.power,
        availability_status=Availability.ONLINE,
        power_source=reading.source,
        uptime_seconds=reading.uptime_seconds,
        last_seen_at=received,
        last_state_change_at=received if state_changed else previous.last_state_change_at,
        last_availability_change_at=(
            received if was_offline else previous.last_availability_change_at
        ),
        updated_at=received,
    )
    return Observation(device, events, state_changed, was_offline or elapsed > timeout)
