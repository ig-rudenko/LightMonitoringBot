import json
import logging
from datetime import UTC, datetime

FIELDS = (
    "device",
    "event_type",
    "queued",
    "notification_id",
    "attempt",
    "reason",
    "retry_at",
    "removed",
    "worker",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        data.update({key: record.__dict__[key] for key in FIELDS if key in record.__dict__})
        return json.dumps(data, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        details = " ".join(
            f"{key}={record.__dict__[key]!r}" for key in FIELDS if key in record.__dict__
        )
        return f"{message} {details}" if details else message


def configure_logging(level: str, output: str) -> None:
    handler = logging.StreamHandler()
    formatter = (
        JsonFormatter()
        if output == "json"
        else TextFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # URL Telegram содержит токен, поэтому транспортный журнал отключён.
    for name in ("httpx", "httpcore", "httpcore.proxy", "aiosqlite"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
