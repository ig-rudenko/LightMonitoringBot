import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from app.application.ports import NotificationSender, NotificationStore

logger = logging.getLogger(__name__)


class NotificationWorker:
    def __init__(
        self,
        store: NotificationStore,
        sender: NotificationSender,
        clock: Callable[[], datetime],
        lease: timedelta,
        max_attempts: int,
        initial_delay: int,
        max_delay: int,
    ) -> None:
        self.store = store
        self.sender = sender
        self.clock = clock
        self.lease = lease
        self.max_attempts = max_attempts
        self.initial_delay = initial_delay
        self.max_delay = max_delay

    async def send_one(self) -> bool:
        job = await self.store.claim(self.clock(), self.lease, self.max_attempts)
        if job is None:
            return False
        result = await self.sender.send(job.recipient, job.message)
        now = self.clock()
        retry_at = None
        if result.retryable and job.attempts < self.max_attempts:
            exponent = min(job.attempts - 1, self.max_delay.bit_length())
            delay = min(self.initial_delay * 2**exponent, self.max_delay)
            retry_at = now + timedelta(seconds=max(delay, result.retry_after))

        await self.store.finish(job, now, result.error, retry_at)
        fields = {"notification_id": job.id, "attempt": job.attempts}
        if result.error is None:
            logger.info("Уведомление отправлено", extra=fields)
        elif retry_at is not None:
            logger.warning(
                "Назначена повторная отправка уведомления",
                extra=fields | {"reason": result.error, "retry_at": retry_at.isoformat()},
            )
        else:
            logger.error(
                "Доставка уведомления завершилась ошибкой",
                extra=fields
                | {
                    "reason": result.error,
                },
            )
        return True
