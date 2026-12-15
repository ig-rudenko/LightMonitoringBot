from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        return value.astimezone(UTC).replace(tzinfo=None) if value is not None else None

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


metadata = MetaData()
devices = Table(
    "devices",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(128), nullable=False, unique=True),
    Column("display_name", String(256)),
    Column("description", Text),
    Column("mains_power", Boolean, nullable=False),
    Column("power_status", String(16), nullable=False),
    Column("availability_status", String(8), nullable=False),
    Column("power_source", String(8), nullable=False),
    Column("uptime_seconds", Integer, nullable=False),
    Column("first_seen_at", UTCDateTime, nullable=False),
    Column("last_seen_at", UTCDateTime, nullable=False),
    Column("last_state_change_at", UTCDateTime, nullable=False),
    Column("last_availability_change_at", UTCDateTime, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    Index("ix_devices_availability_seen", "availability_status", "last_seen_at", "id"),
)
telemetry = Table(
    "telemetry",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("device_id", ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("mains_power", Boolean, nullable=False),
    Column("status", String(16), nullable=False),
    Column("source", String(8), nullable=False),
    Column("uptime_seconds", Integer, nullable=False),
    Column("received_at", UTCDateTime, nullable=False),
    Index("ix_telemetry_device_time", "device_id", "received_at", "id"),
    Index("ix_telemetry_received_at", "received_at"),
)
events = Table(
    "events",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("device_id", ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("event_type", String(24), nullable=False),
    Column("previous_state", String(32)),
    Column("current_state", String(32), nullable=False),
    Column("details", JSON, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    Index("ix_events_device_time", "device_id", "created_at", "id"),
    Index("ix_events_created_at", "created_at"),
)
outages = Table(
    "power_outages",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("device_id", ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("started_at", UTCDateTime, nullable=False),
    Column("ended_at", UTCDateTime),
    Column("duration_seconds", Integer),
    Column("is_approximate", Boolean, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    CheckConstraint(
        "(ended_at IS NULL AND duration_seconds IS NULL) OR "
        "(ended_at IS NOT NULL AND duration_seconds IS NOT NULL AND duration_seconds >= 0)",
        name="ck_outage_duration",
    ),
    Index("ix_power_outages_device_time", "device_id", "started_at", "id"),
)
Index(
    "uq_power_outages_open_device",
    outages.c.device_id,
    unique=True,
    sqlite_where=outages.c.ended_at.is_(None),
)
outbox = Table(
    "notification_outbox",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("event_id", ForeignKey("events.id", ondelete="SET NULL")),
    Column("device_id", ForeignKey("devices.id", ondelete="CASCADE"), nullable=False),
    Column("channel", String(16), nullable=False),
    Column("recipient", String(100), nullable=False),
    Column("message", Text, nullable=False),
    Column("status", String(10), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("last_error", String(80)),
    Column("next_attempt_at", UTCDateTime),
    Column("created_at", UTCDateTime, nullable=False),
    Column("sent_at", UTCDateTime),
    UniqueConstraint("event_id", "channel", "recipient", name="uq_outbox_event_recipient"),
    CheckConstraint("status IN ('PENDING','PROCESSING','SENT','FAILED')", name="ck_outbox_status"),
    Index("ix_outbox_status_next", "status", "next_attempt_at", "id"),
    Index("ix_outbox_status_sent", "status", "sent_at"),
    Index("ix_outbox_device_id", "device_id"),
)
