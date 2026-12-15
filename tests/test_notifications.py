import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from conftest import WEBHOOK, reading
from test_monitor import monitor_for, rows

from app.application.notifications import NotificationWorker
from app.domain import Reading
from app.infrastructure.schema import events, outages, outbox, telemetry
from app.infrastructure.sqlite import SQLiteStore, build_engine
from app.infrastructure.telegram import Telegram
from app.main import create_app


@pytest.mark.parametrize(
    ("http_status", "body", "error", "retry"),
    [
        (200, {"ok": False, "error_code": 403}, "telegram_http_403", False),
        (400, {"ok": False}, "telegram_http_400", False),
        (502, {"ok": False}, "telegram_http_502", True),
        (200, {}, "telegram_invalid_response", True),
    ],
)
async def test_telegram_api_errors(http_status, body, error, retry):
    transport = httpx.MockTransport(lambda req: httpx.Response(http_status, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await Telegram(client, "123:test", 1).send("-100:42", "проверка")
    assert result.error == error and result.retryable is retry


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (httpx.ProxyError, "proxy_error"),
        (httpx.ReadTimeout, "telegram_timeout"),
        (httpx.ConnectError, "telegram_network_error"),
    ],
)
async def test_transport_errors(exc, reason):
    def fail(request):
        raise exc("Строка ошибки может содержать секрет", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        result = await Telegram(client, "123:test", 1).send("-100", "данные")
    assert result.error == reason and result.retryable


@pytest.mark.parametrize("rate_limited", [False, True])
async def test_retry_backoff_rate_limit_and_success(store, settings, clock, rate_limited):
    await monitor_for(store, settings).receive(Reading(**reading(power=False)), clock())
    requests = []

    def handler(request):
        assert request.url.path == "/bot123:test/sendMessage"
        payload = json.loads(request.content)
        assert payload["chat_id"] == "-10001"
        assert payload["message_thread_id"] == 42
        assert payload["parse_mode"] == "HTML"
        requests.append(payload)
        if len(requests) == 1 and rate_limited:
            return httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "parameters": {"retry_after": 73},
                },
            )
        if len(requests) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker = NotificationWorker(
            store, Telegram(client, "123:test", 1), clock, timedelta(seconds=30), 3, 5, 15
        )
        assert await worker.send_one()
        delay = 73 if rate_limited else 5
        assert (await rows(store, outbox))[0].next_attempt_at == clock() + timedelta(seconds=delay)
        assert not await worker.send_one()
        clock.advance(seconds=delay)
        assert await worker.send_one()
        assert (await rows(store, outbox))[0].next_attempt_at == clock() + timedelta(seconds=10)
        clock.advance(seconds=10)
        assert await worker.send_one()
    result = (await rows(store, outbox))[0]
    assert result.status == "SENT" and result.sent_at == clock() and result.attempts == 3


async def test_expired_processing_is_recovered_after_restart(store, settings, clock):
    await monitor_for(store, settings).receive(Reading(**reading(power=False)), clock())
    lease = timedelta(seconds=10)
    claimed = await store.claim(clock(), lease, 3)
    assert claimed is not None
    assert await store.claim(clock(), lease, 3) is None

    engine = build_engine(settings.database_url, settings.sqlite_busy_timeout_ms)
    restarted = SQLiteStore(engine)
    try:
        assert await restarted.claim(clock(), lease, 3) is None
        clock.advance(seconds=10)
        results = await asyncio.gather(*[restarted.claim(clock(), lease, 3) for _ in range(4)])
        (recovered,) = [job for job in results if job is not None]
        assert recovered.id == claimed.id and recovered.attempts == 2
        await store.finish(claimed, clock(), None, None)
        assert (await rows(restarted, outbox))[0].status == "PROCESSING"
        await restarted.finish(recovered, clock(), None, None)
        assert (await rows(restarted, outbox))[0].status == "SENT"
    finally:
        await engine.dispose()


async def test_cleanup_keeps_outages_and_unsent_notifications(store, settings, clock):
    monitor = monitor_for(store, settings)
    await monitor.receive(Reading(**reading(power=False)), clock())
    sent = await store.claim(clock(), timedelta(seconds=10), 3)
    await store.finish(sent, clock(), None, None)
    await monitor.receive(Reading(**reading("pending", power=False)), clock())
    await monitor.receive(Reading(**reading("failed", power=False)), clock())
    job = await store.claim(clock(), timedelta(seconds=10), 3)
    await store.finish(job, clock(), "telegram_http_403", None)
    clock.advance(days=400)
    await monitor.receive(Reading(**reading("recent")), clock())
    removed = await store.cleanup(
        clock() - timedelta(days=30),
        clock() - timedelta(days=365),
        clock() - timedelta(days=30),
    )
    assert removed == {"telemetry": 3, "events": 6, "notification_outbox": 1}
    assert len(await rows(store, telemetry)) == len(await rows(store, events)) == 1
    assert len(await rows(store, outages)) == 3
    jobs = await rows(store, outbox)
    assert {job.status for job in jobs} == {"PENDING", "FAILED"}
    assert all(job.event_id is None for job in jobs)


async def test_webhook_does_not_wait_for_telegram(settings, store, clock):
    started = asyncio.Event()
    release = asyncio.Event()

    async def unavailable(request):
        started.set()
        await release.wait()
        return httpx.Response(403, json={"ok": False})

    config = settings.model_copy(update={"notification_worker_interval": 0.02})
    app = create_app(config, clock=clock, telegram_transport=httpx.MockTransport(unavailable))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        try:
            response = await asyncio.wait_for(
                client.post(
                    "/api/v1/power/",
                    headers=WEBHOOK,
                    json=reading(power=False),
                ),
                1,
            )
            assert response.status_code == 200 and response.json()["notification_queued"]
            await asyncio.wait_for(started.wait(), 1)
            assert len(await rows(store, telemetry)) == 1
            assert (await rows(store, outbox))[0].status == "PROCESSING"
        finally:
            release.set()
    assert (await rows(store, outbox))[0].status == "FAILED"
