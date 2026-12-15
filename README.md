# Power Monitor

Сервис принимает события и heartbeat от ESP32 с ESPHome, хранит их в SQLite и отправляет уведомления в Telegram. Для каждого устройства отдельно отслеживаются наличие внешнего питания и доступность по сети. Python 3.14+, FastAPI, SQLAlchemy Async, HTTPX.

## Архитектура

- `app/domain.py` описывает состояния и вычисляет переходы по показаниям и серверному времени.
- `app/application/` содержит сценарии мониторинга, отправки уведомлений и интерфейсы хранилища и доставки.
- `app/infrastructure/` реализует хранение в SQLite и доставку через Telegram Bot API.
- `app/api.py` проверяет авторизацию и входные данные. `app/main.py` связывает компоненты и управляет фоновыми задачами.

```mermaid
flowchart LR
    ESP["ESP32 / ESPHome"] -->|HTTPS| NG["Nginx"]
    NG --> API["FastAPI"]
    Admin["Административный клиент"] --> NG
    API --> UseCase["Сценарии мониторинга"]
    Availability["Проверка доступности"] --> UseCase
    UseCase --> Domain["Правила переходов"]
    UseCase -->|Одна транзакция| DB[("SQLite и outbox")]
    API -->|Чтение| DB
    DB --> Worker["Обработчик уведомлений"]
    Worker --> Proxy["HTTP / HTTPS / SOCKS5"]
    Proxy --> Telegram["Telegram Bot API"]
    Cleanup["Пакетная очистка"] --> DB
```

Сервис записывает каждый валидный вебхук, в том числе повторный heartbeat. Первое показание регистрирует устройство. При первом показании с батареи также создаётся событие отключения и открывается приблизительный интервал. Изменения питания или доступности создают события. Временная метка вебхука берётся на сервере. Показания, которые обрабатываются после более свежего вебхука, сохраняются в историю.

Недоступность начинается через `DEVICE_OFFLINE_TIMEOUT_SECONDS` после последнего вебхука и заканчивается при следующем показании. Если проверка ещё не успела заметить превышение порога, запись о потере и восстановлении связи создаётся при следующем вебхуке. Если после паузы обнаружилось изменение питания, сервис сохраняет время наблюдения и помечает отключение как приблизительное. Уменьшение `uptime_seconds` считается возможной перезагрузкой, если оно не согласуется с переполнением 32-битного счётчика секунд.

## Развёртывание

Корневой каталог проекта называется `LightMonitoringBot`. Файл настроек `.env` создаётся в этом каталоге из `.env.example`.

### Docker Compose

```bash
git clone https://github.com/ig-rudenko/LightMonitoringBot.git LightMonitoringBot
cd LightMonitoringBot
```

1. Выполните `cp .env.example .env` и установите права `chmod 600 .env` на Linux. Задайте два разных токена, например сгенерируйте каждый командой `openssl rand -hex 32`. Укажите параметры Telegram и прокси либо установите `TELEGRAM_ENABLED=false`.
2. Выполните `docker compose up -d --build --wait`. Перед Uvicorn контейнер выполнит миграции Alembic. SQLite хранится в томе `monitor-data`. HTTP-порт опубликован на `127.0.0.1:8000`.
3. Скопируйте [конфигурацию Nginx](nginx/power-monitor.conf) в каталог конфигураций, подключённый внутри блока `http`. Замените домен, пути сертификатов и добавьте разрешённые подсети для административного доступа. Проверьте конфигурацию командой `sudo nginx -t` и примените её через `sudo systemctl reload nginx`.
4. Проверьте `curl --fail http://127.0.0.1:8000/health/ready` и отправьте тестовый запрос через HTTPS.

### Linux без Docker (systemd)

Понадобятся Linux с systemd, Git и `uv`. Клонируйте проект в `/opt/LightMonitoringBot`. Python 3.14, виртуальное окружение и `.env` также будут лежать в этом каталоге.

```bash
umask 022
sudo install -d -m 0755 -o "$(id -u)" -g "$(id -g)" /opt/LightMonitoringBot
git clone https://github.com/ig-rudenko/LightMonitoringBot.git /opt/LightMonitoringBot
cd /opt/LightMonitoringBot
UV_PYTHON_INSTALL_DIR=/opt/LightMonitoringBot/.python \
  uv sync --locked --no-dev --managed-python --python 3.14
test -e .env || install -m 0600 .env.example .env
```

Откройте `.env` и укажите `APP_HOST=127.0.0.1`, `DATABASE_URL=sqlite+aiosqlite:////var/lib/power-monitor/power-monitor.db`, два разных Bearer-токена и настройки Telegram. Для запуска без уведомлений установите `TELEGRAM_ENABLED=false`. systemd читает `/opt/LightMonitoringBot/.env` с правами root и передаёт переменные миграциям и приложению.

```bash
sudo install -m 0644 scripts/systemd/power-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now power-monitor.service
curl --fail http://127.0.0.1:8000/health/ready
sudo journalctl -u power-monitor.service -n 50
```

systemd создаёт каталог `/var/lib/power-monitor` для SQLite и запускает миграции Alembic перед Uvicorn. Для применения настроек выполните `sudo systemctl restart power-monitor.service`. Для доступа извне настройте Nginx по шагу 3 инструкции Docker Compose. Для обновления сделайте резервную копию БД, остановите службу, обновите файлы проекта и зависимости, затем запустите службу. Запускайте только один экземпляр на выбранной БД и порту. [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

### Локальная разработка

Для разработки с установленным [uv](https://docs.astral.sh/uv/) используйте `uv sync --locked`. В локальном `.env` задайте `DATABASE_URL=sqlite+aiosqlite:///./data/power-monitor.db`, затем выполните:

```bash
uv run alembic upgrade head
uv run python -m app.main
```

### Telegram и прокси

Создайте бота через `@BotFather`. Откройте личный чат и отправьте боту `/start` либо добавьте его в группу или канал с разрешением отправлять сообщения. Получите `chat.id` и, для темы, `message_thread_id` из входящего обновления бота, например из ответа метода `getUpdates` после тестового сообщения. Для нескольких получателей перечислите чаты через запятую. Суффикс `:topic_id` задаёт тему конкретного чата. Чат без суффикса использует `TELEGRAM_MESSAGE_THREAD_ID`, если переменная задана. Пример `TELEGRAM_CHAT_IDS=-1001234567890:42,-1009876543210`. [Telegram Bot API](https://core.telegram.org/bots/api)

Укажите `TELEGRAM_PROXY_ENABLED=true` и адрес в `TELEGRAM_PROXY_URL`. Поддерживаются `http://user:pass@proxy.example.com:3128`, `https://user:pass@proxy.example.com:443` и `socks5://user:pass@proxy.example.com:1080`. Схема HTTPS обозначает TLS до самого прокси. Специальные символы в логине и пароле URL-кодируются. `TELEGRAM_PROXY_ENABLED=false` включает прямое подключение. HTTPS к Telegram проверяется в обоих режимах. [HTTPX Proxying](https://www.python-httpx.org/advanced/proxies/)

### Настройки

Значения с примерами приведены в [.env.example](.env.example). Параметры времени задаются в секундах, кроме явно названных миллисекунд и дней.

| Переменные | Назначение |
|---|---|
| `APP_NAME`, `APP_HOST`, `APP_PORT` | Имя сервиса и адрес Uvicorn. Для Compose оставьте `APP_HOST=0.0.0.0`. |
| `APP_TIMEZONE`, `DEBUG` | Часовой пояс уведомлений и включение Swagger/OpenAPI. SQLite и API используют UTC. |
| `DATABASE_URL`, `SQLITE_BUSY_TIMEOUT_MS` | Путь к файлу SQLite через `sqlite+aiosqlite` и время ожидания блокировки. |
| `WEBHOOK_TOKEN`, `ADMIN_API_TOKEN` | Раздельные Bearer-токены записи и чтения. |
| `TELEGRAM_ENABLED`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_IDS`, `TELEGRAM_MESSAGE_THREAD_ID` | Включение доставки, токен бота, список чатов и общая тема. |
| `TELEGRAM_PROXY_ENABLED`, `TELEGRAM_PROXY_URL` | Включение и адрес прокси. |
| `TELEGRAM_CONNECT_TIMEOUT`, `TELEGRAM_REQUEST_TIMEOUT` | Лимит соединения и общий лимит отправки одной попытки. |
| `NOTIFICATION_MAX_ATTEMPTS`, `NOTIFICATION_RETRY_INITIAL_SECONDS`, `NOTIFICATION_RETRY_MAX_SECONDS`, `NOTIFICATION_WORKER_INTERVAL` | Лимит попыток, границы экспоненциальной задержки и интервал опроса очереди. Telegram `retry_after` может превышать максимальную задержку. |
| `HEARTBEAT_INTERVAL_SECONDS`, `DEVICE_OFFLINE_TIMEOUT_SECONDS`, `DEVICE_CHECK_INTERVAL_SECONDS` | Ожидаемый интервал heartbeat, порог недоступности и интервал проверки. Изменение интервала heartbeat в сервисе требует соответствующей настройки прошивки. |
| `NOTIFY_ON_DEVICE_REGISTRATION`, `NOTIFY_ON_DEVICE_REBOOT`, `NOTIFY_ON_DEVICE_OFFLINE`, `NOTIFY_ON_DEVICE_ONLINE` | Уведомления о регистрации, возможной перезагрузке, потере и восстановлении связи. |
| `TELEMETRY_RETENTION_DAYS`, `EVENTS_RETENTION_DAYS`, `NOTIFICATIONS_RETENTION_DAYS`, `CLEANUP_INTERVAL_SECONDS` | Срок хранения телеметрии, событий и отправленных уведомлений, а также интервал очистки. |
| `LOG_LEVEL`, `LOG_FORMAT` | Уровень журнала и формат `json` или `text`. |

#### Docker Secrets

Для каждого секрета используйте отдельный файл в `/run/secrets` с именем переменной. Удалите соответствующее значение из `.env` и окружения, поскольку переменные окружения и `.env` имеют приоритет над файлами секретов. Для монтирования файлов Compose можно создать отдельный `compose.secrets.yaml`:

```yaml
services:
  power-monitor:
    secrets: [WEBHOOK_TOKEN, ADMIN_API_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_PROXY_URL]
secrets:
  WEBHOOK_TOKEN:
    file: /opt/power-monitor-secrets/webhook
  ADMIN_API_TOKEN:
    file: /opt/power-monitor-secrets/admin
  TELEGRAM_BOT_TOKEN:
    file: /opt/power-monitor-secrets/telegram
  TELEGRAM_PROXY_URL:
    file: /opt/power-monitor-secrets/proxy
```

Предоставьте пользователю контейнера UID 10001 доступ на чтение файлов. Для rootful Docker без переназначения UID используйте владельца 10001 и права `0400`. Запускайте Compose с обоими файлами: `docker compose -f compose.yaml -f compose.secrets.yaml up -d --build --wait`.

### ESPHome

В [конфигурации ESPHome](esphome/power-monitor.yaml) укажите уникальный `device_name` и GPIO, получающий изолированный низковольтный сигнал наличия питания. Для данного примера высокий уровень означает наличие питания. При необходимости подберите вход и полярность под плату. ESP32 и сетевое оборудование должны оставаться доступными при отключении питания, чтобы вебхук дошёл во время отключения.

Создайте `esphome/secrets.yaml` рядом с конфигурацией:

```yaml
wifi_ssid: "Имя Wi-Fi"
wifi_password: "Пароль Wi-Fi"
power_monitor_url: "https://power-monitor.example.com/api/v1/power/"
power_monitor_authorization: "Bearer СЕКРЕТ_ВЕБХУКА"
```

Проверьте конфигурацию `esphome config esphome/power-monitor.yaml`, затем загрузите прошивку `esphome run esphome/power-monitor.yaml`. Вебхук отправляется при изменении GPIO и каждые 30 секунд. Используйте HTTPS-сертификат, которому доверяет ESP32. [ESPHome HTTP Request](https://esphome.io/components/http_request/)

## HTTP API

```bash
BASE=https://power-monitor.example.com
curl --fail-with-body "$BASE/api/v1/power/" \
  -H "Authorization: Bearer $WEBHOOK_TOKEN" \
  -H 'Content-Type: application/json' \
  --data '{"device":"power-monitor","mains_power":false,"status":"power_lost","source":"battery","uptime_seconds":3625}'

curl --fail-with-body 'http://127.0.0.1:8000/api/v1/devices/' \
  -H "Authorization: Bearer $ADMIN_API_TOKEN"

curl --fail-with-body -G 'http://127.0.0.1:8000/api/v1/devices/power-monitor/history/' \
  -H "Authorization: Bearer $ADMIN_API_TOKEN" \
  --data-urlencode 'start=2026-12-15T00:00:00Z' --data-urlencode 'end=2026-12-16T00:00:00Z' \
  --data-urlencode 'order=asc' --data-urlencode 'limit=50' --data-urlencode 'offset=0'
```

`GET /api/v1/devices/{device_id}/` возвращает текущее состояние. Идентификатором служит `name` или числовой `id`; при совпадении выбирается имя. Подмаршруты `history/`, `events/` и `outages/` возвращают `items`, `limit` и `offset`. Границы `start` и `end` включительные, в формате ISO 8601 с часовым поясом. Для отключений фильтр применяется к `started_at`. Сортировка по умолчанию `desc`, размер страницы по умолчанию 100, максимум 500. `GET /health/live` проверяет доступность процесса, `GET /health/ready` также проверяет соединение с БД и наличие таблиц.

## База данных и миграции

| Таблица | Данные |
|---|---|
| `devices` | Имя, описание, текущие состояния и серверное время последнего вебхука. |
| `telemetry` | Все принятые вебхуки с временем получения. |
| `events` | История регистрации, изменений питания, изменений доступности и возможных перезагрузок. |
| `power_outages` | Начало, окончание, длительность и признак приблизительности. Частичный уникальный индекс разрешает одно открытое отключение на устройство. |
| `notification_outbox` | Отдельная запись для каждого получателя события, текст, статус и счётчик попыток. |

Очистка выполняется пакетами по 200 строк с короткими транзакциями и пассивным WAL checkpoint. По умолчанию телеметрия хранится 30 дней, события 365 дней, успешно отправленные уведомления 30 дней. История отключений и неотправленные уведомления хранятся бессрочно. Если событие истекло раньше уведомления, запись очереди сохраняет текст и получателя. [SQLite WAL](https://sqlite.org/wal.html)

Состояния, события и очередь записываются атомарно. Рабочий процесс отправляет сообщения после коммита, повторяет временные ошибки и подбирает зависшие задания после истечения срока обработки. Доставка устроена по принципу at-least-once в пределах настроенной политики повторов. Если процесс остановится после отправки в Telegram и до отметки `SENT` в SQLite, это сообщение может прийти повторно. Постоянные ошибки и исчерпание попыток переводят задачу в `FAILED`.

При обновлении сделайте копию БД, остановите сервис, соберите образ и запустите Compose. Миграция будет применена при запуске. Для ручной проверки ревизии запустите `uv run alembic current` или `docker compose exec power-monitor alembic current`. Локально `uv run alembic check` проверяет соответствие применённой схемы моделям. Для новой ревизии используйте `uv run alembic revision --autogenerate -m schema_change`, затем проверьте сгенерированный SQL и примените `uv run alembic upgrade head`.

## Резервное копирование и восстановление

На Linux скрипт использует SQLite Online Backup API, проверяет целостность копии, сжимает её и записывает SHA-256. Базу можно копировать при работающем сервисе. Для Docker команда запускается из каталога с `compose.yaml`:

```bash
BACKUP_SOURCE=compose BACKUP_DIR=./backups BACKUP_RETENTION_DAYS=14 \
  bash scripts/backup.sh /data/power-monitor.db
```

Для локальной БД используйте `BACKUP_SOURCE=local bash scripts/backup.sh ./data/power-monitor.db`. При установке без Docker используйте:

```bash
sudo env BACKUP_DIR=/var/backups/power-monitor \
  BACKUP_PYTHON=/opt/LightMonitoringBot/.venv/bin/python \
  bash /opt/LightMonitoringBot/scripts/backup.sh /var/lib/power-monitor/power-monitor.db
```

Примеры ежедневного запуска доступны в [службе systemd](scripts/systemd/power-monitor-backup.service) и [таймере](scripts/systemd/power-monitor-backup.timer). Для установки без Docker из копии службы резервного копирования удалите зависимости от `docker.service`, укажите `Environment=BACKUP_SOURCE=local BACKUP_PYTHON=/opt/LightMonitoringBot/.venv/bin/python` и измените путь к БД в `ExecStart` на `/var/lib/power-monitor/power-monitor.db`. Установите файлы в `/etc/systemd/system`, выполните `sudo systemctl daemon-reload` и `sudo systemctl enable --now power-monitor-backup.timer`.

Для восстановления с Docker сначала создайте свежую резервную копию текущей базы. Проверьте SHA-256 выбранного архива из его каталога. Затем остановите сервис и примените копию:

```bash
archive=power-monitor-20261215T000000000000000Z.db.gz  # Подставьте имя вашего архива.
(cd backups && sha256sum -c "$archive.sha256") || exit 1
docker compose stop power-monitor
set -o pipefail
gzip -dc "backups/$archive" | docker compose run --rm --no-deps -T --entrypoint python power-monitor -c '
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from app.config import DatabaseSettings
import shutil, sqlite3, sys

db = DatabaseSettings().database_path()
with NamedTemporaryFile(dir=db.parent, delete=False) as copy:
    temp = Path(copy.name)
    shutil.copyfileobj(sys.stdin.buffer, copy)
try:
    with closing(sqlite3.connect(temp.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SystemExit("Повреждённая резервная копия")
    if db.exists():
        with closing(sqlite3.connect(db)) as conn:
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise SystemExit("Закройте все подключения к существующей базе")
    if any(Path(f"{db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise SystemExit("У базы остались сопутствующие файлы. Проверьте, что SQLite закрыта.")
    temp.replace(db)
finally:
    temp.unlink(missing_ok=True)
' || exit 1
docker compose up -d --wait
```

Для локального запуска выполните тот же Python-код в окружении приложения после остановки Uvicorn. После восстановления проверьте `/health/ready` и состояние устройств. Уведомления, которые были ожидающими на момент снимка, снова попадут в обработку.

## Диагностика и ограничения

| Признак | Что проверить |
|---|---|
| HTTP 401 | Заголовок `Authorization: Bearer …` и соответствующий токен. |
| HTTP 422 | Типы и согласованность `mains_power`, `status`, `source`, а для истории часовой пояс дат. |
| HTTP 503 или контейнер `unhealthy` | Логи Compose, текущую миграцию, право записи в том и доступность диска. |
| Устройство `OFFLINE` | Доступность ESP32 и роутера от резервного питания, сертификат HTTPS и доставку heartbeat. |
| Уведомление остаётся в очереди | Лог `docker compose logs power-monitor`, адрес прокси, права бота и ID темы. Для ответа 429 обработчик ожидает интервал Telegram. |
| Растёт файл WAL или размер БД | Место на диске, долгие читающие подключения и выполнение очистки. SQLite повторно использует свободные страницы файла. |

Запускайте один экземпляр сервиса с одним worker Uvicorn на локальной файловой системе. SQLite сериализует записи. Рост числа устройств увеличивает конкуренцию за запись и размер истории. Для горизонтального масштабирования понадобится хранилище с поддержкой конкурентной записи и координация фоновых обработчиков. Изменения питания между двумя одинаковыми показаниями при отсутствии связи невозможно восстановить по текущему протоколу.

## Проверки

```bash
uv sync --locked
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Тесты используют временную SQLite с миграцией Alembic и HTTPX MockTransport для Telegram.
