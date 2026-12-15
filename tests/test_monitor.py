import asyncio
from dataclasses import replace
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import ADMIN, WEBHOOK, reading
from sqlalchemy import select

from app.application.monitor import Monitor, format_message
from app.domain import UPTIME_MAX, Event, EventType, Power, Reading
from app.infrastructure.schema import events, outages, outbox, telemetry
from app.main import create_app

POWER = "/api/v1/power/"
DEVICE = "/api/v1/devices/power-monitor/"


async def rows(store, table):
    async with store.engine.connect() as conn:
        return (await conn.execute(select(table).order_by(table.c.id))).all()


def monitor_for(store, settings):
    return Monitor(
        store,
        timedelta(seconds=120),
        ZoneInfo("Europe/Moscow"),
        settings.recipients(),
        settings.notification_events(),
    )


async def test_auth_health_and_registration(client, store):
    assert (await client.get("/health/live")).json() == {"status": "ok"}
    assert (await client.get("/health/ready")).status_code == 200
    assert (await client.get("/openapi.json")).status_code == 200
    assert (await client.post(POWER, json=reading())).status_code == 401
    wrong = await client.post(POWER, headers=ADMIN, json=reading())
    assert wrong.status_code == 401
    assert wrong.headers["www-authenticate"] == "Bearer"
    response = await client.post(POWER, headers=WEBHOOK, json=reading())
    assert response.status_code == 200
    assert response.json() == {
        "device": "power-monitor",
        "success": True,
        "state_changed": True,
        "notification_queued": False,
    }
    assert (await client.get(DEVICE, headers=WEBHOOK)).status_code == 401
    devices = (await client.get("/api/v1/devices/", headers=ADMIN)).json()
    assert len(devices) == 1
    assert devices[0]["power_status"] == "POWER_OK"
    assert (
        await client.get(f"/api/v1/devices/{devices[0]['id']}/", headers=ADMIN)
    ).status_code == 200
    assert (await client.get("/api/v1/devices/absent/", headers=ADMIN)).status_code == 404
    assert [row.event_type for row in await rows(store, events)] == ["DEVICE_REGISTERED"]


@pytest.mark.parametrize(
    "body",
    [
        b"{invalid",
        b"[]",
        b'{"device":"node","mains_power":"false","status":"power_lost","source":"battery","uptime_seconds":1}',
        b'{"device":"node","mains_power":true,"status":"power_lost","source":"battery","uptime_seconds":1}',
        b'{"device":"node","mains_power":false,"status":"power_lost","source":"battery","uptime_seconds":-1}',
    ],
)
async def test_invalid_payload(client, store, body):
    response = await client.post(
        POWER,
        headers=WEBHOOK | {"Content-Type": "application/json"},
        content=body,
    )
    assert response.status_code == 422
    assert await rows(store, telemetry) == []


async def test_power_transition_duration_and_history(client, store, clock):
    assert (await client.post(POWER, headers=WEBHOOK, json=reading())).status_code == 200
    clock.advance(seconds=20)
    lost_at = clock().isoformat()
    lost = (await client.post(POWER, headers=WEBHOOK, json=reading(power=False))).json()
    assert lost["state_changed"] and lost["notification_queued"]
    opened = (await client.get(DEVICE + "outages/", headers=ADMIN)).json()["items"][0]
    assert opened["ended_at"] is None and opened["duration_seconds"] is None
    clock.advance(seconds=30)
    duplicate = (await client.post(POWER, headers=WEBHOOK, json=reading(power=False))).json()
    assert not duplicate["state_changed"] and not duplicate["notification_queued"]
    clock.advance(seconds=30)
    restored = (await client.post(POWER, headers=WEBHOOK, json=reading())).json()
    assert restored["state_changed"] and restored["notification_queued"]
    closed = (await rows(store, outages))[0]
    assert closed.duration_seconds == 60 and not closed.is_approximate
    history = await client.get(
        DEVICE + "history/",
        headers=ADMIN,
        params={
            "start": lost_at,
            "end": clock().isoformat(),
            "order": "asc",
            "limit": 1,
            "offset": 1,
        },
    )
    assert history.status_code == 200
    assert [item["id"] for item in history.json()["items"]] == [3]
    assert (
        await client.get(DEVICE + "history/?start=2026-12-15T07:00:00", headers=ADMIN)
    ).status_code == 422
    assert (await client.get(DEVICE + "events/", headers=ADMIN)).json()["items"][0][
        "event_type"
    ] == "POWER_RESTORED"
    assert len(await rows(store, telemetry)) == 4
    assert len(await rows(store, outbox)) == 2


async def test_concurrent_webhooks_and_multiple_devices(client, store):
    replies = await asyncio.gather(
        *[client.post(POWER, headers=WEBHOOK, json=reading(power=False)) for _ in range(12)],
        client.post(POWER, headers=WEBHOOK, json=reading("separate")),
    )
    assert all(result.status_code == 200 for result in replies)
    assert sum(result.json()["notification_queued"] for result in replies) == 1
    assert sum(result.json()["state_changed"] for result in replies) == 2
    assert len(await rows(store, telemetry)) == 13
    assert len(await rows(store, outbox)) == 1
    intervals = await rows(store, outages)
    assert len(intervals) == 1 and intervals[0].is_approximate
    assert (await store.get_device("separate")).mains_power


async def test_offline_online_and_approximate_outage(client, store, settings, clock):
    await client.post(POWER, headers=WEBHOOK, json=reading())
    monitor = monitor_for(store, settings)
    clock.advance(seconds=120)
    assert await monitor.check_availability(clock()) == 0
    clock.advance(seconds=10)
    assert await monitor.check_availability(clock()) == 1
    assert await monitor.check_availability(clock()) == 0
    device = await store.get_device("power-monitor")
    assert device.availability_status == "OFFLINE"
    assert device.power_status == "POWER_OK"
    assert not await rows(store, outages)

    clock.advance(seconds=20)
    response = await client.post(POWER, headers=WEBHOOK, json=reading(power=False))
    assert response.json()["notification_queued"]
    observed = await rows(store, events)
    assert [event.event_type for event in observed] == [
        "DEVICE_REGISTERED",
        "DEVICE_OFFLINE",
        "DEVICE_ONLINE",
        "POWER_LOST",
    ]
    assert observed[2].details["duration_seconds"] == 30
    opened = (await rows(store, outages))[0]
    assert opened.is_approximate and opened.started_at == clock()
    clock.advance(seconds=30)
    await client.post(POWER, headers=WEBHOOK, json=reading())
    assert (await rows(store, events))[-1].details == {
        "duration_seconds": 30,
        "is_approximate": True,
    }


async def test_restart_retains_state_and_late_heartbeat_recovers_availability(
    client, store, settings, clock
):
    await client.post(POWER, headers=WEBHOOK, json=reading(power=False))
    restart = create_app(settings.model_copy(update={"telegram_enabled": False}), clock=clock)
    async with restart.router.lifespan_context(restart):
        clock.advance(seconds=30)
        observation = await monitor_for(store, settings).receive(
            Reading(**reading(power=False)), clock()
        )
        assert not observation.state_changed and not observation.notification_queued
        clock.advance(seconds=240)
        observation = await monitor_for(store, settings).receive(
            Reading(**reading(power=False)), clock()
        )
        assert not observation.state_changed and observation.notification_queued
    assert [event.event_type for event in await rows(store, events)].count("POWER_LOST") == 1
    assert len(await rows(store, outages)) == 1
    assert len(await rows(store, telemetry)) == 3


async def test_reboot_and_wrap(client, store, clock):
    await client.post(POWER, headers=WEBHOOK, json=reading(uptime=UPTIME_MAX - 2))
    clock.advance(seconds=10)
    await client.post(POWER, headers=WEBHOOK, json=reading(uptime=7))
    clock.advance(seconds=30)
    await client.post(POWER, headers=WEBHOOK, json=reading(uptime=0))
    assert [event.event_type for event in await rows(store, events)] == [
        "DEVICE_REGISTERED",
        "DEVICE_REBOOTED",
    ]


async def test_stale_observation_is_stored_without_reverting_state(store, settings, clock):
    monitor = monitor_for(store, settings)
    old = clock()
    clock.advance(seconds=10)
    await monitor.receive(Reading(**reading()), clock())
    result = await monitor.receive(Reading(**reading(power=False)), old)
    assert not result.state_changed
    assert len(await rows(store, telemetry)) == 2
    assert (await store.get_device("power-monitor")).mains_power


async def test_transaction_rolls_back_if_enqueue_fails(client, store):
    async with store.engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TRIGGER reject_outbox BEFORE INSERT ON notification_outbox "
            "BEGIN SELECT RAISE(ABORT, 'outbox'); END"
        )
    response = await client.post(POWER, headers=WEBHOOK, json=reading(power=False))
    assert response.status_code == 503
    assert await store.get_device("power-monitor") is None
    for table in (telemetry, events, outages, outbox):
        assert await rows(store, table) == []


async def test_optional_registration_multirecipient_and_html(store, settings, clock):
    config = settings.model_copy(
        update={
            "notify_on_device_registration": True,
            "telegram_chat_ids": "-100:42,-100:42,-101,@channel:4",
            "telegram_message_thread_id": 25,
        }
    )
    monitor = monitor_for(store, config)
    reading_input = Reading(**reading("<Устройство>"))
    assert (await monitor.receive(reading_input, clock())).notification_queued
    assert [row.recipient for row in await rows(store, outbox)] == [
        "-100:42",
        "-101:25",
        "@channel:4",
    ]
    device = replace(await store.get_device("<Устройство>"), display_name="Цех <1>")
    message = format_message(
        device,
        Event(
            EventType.POWER_RESTORED,
            Power.POWER_LOST,
            Power.POWER_OK,
            {
                "duration_seconds": 1890,
            },
        ),
        clock(),
        ZoneInfo("Europe/Moscow"),
    )
    assert "&lt;Устройство&gt;" in message and "Цех &lt;1&gt;" in message
    assert "31 мин. 30 сек." in message and "10:00:00" in message
