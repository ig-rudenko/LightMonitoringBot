import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.application.monitor import Monitor
from app.application.ports import DeviceQueries, History, Page
from app.config import Settings
from app.domain import UPTIME_MAX, Device, Reading

bearer = HTTPBearer(auto_error=False)
type Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
type Limit = Annotated[int, Query(ge=1, le=500)]
type Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
type Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^/\p{Cc}]+$")]


class ReadingBody(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    device: Identifier
    mains_power: bool
    status: Literal["power_ok", "power_lost"]
    source: Literal["mains", "battery"]
    uptime_seconds: Annotated[int, Field(ge=0, le=UPTIME_MAX)]

    @model_validator(mode="after")
    def check_consistency(self) -> ReadingBody:
        expected = ("power_ok", "mains") if self.mains_power else ("power_lost", "battery")
        if (self.status, self.source) != expected:
            raise ValueError("mains_power, status и source должны описывать одно состояние")
        return self


class PowerResponse(BaseModel):
    success: bool = True
    device: str
    state_changed: bool
    notification_queued: bool


class HistoryResponse(BaseModel):
    items: Sequence[Mapping[str, object]]
    limit: int
    offset: int


def authorize(token: str) -> Callable[..., None]:
    expected = token.encode("utf-8")

    def check(credentials: Credentials) -> None:
        if credentials is None or not secrets.compare_digest(
            credentials.credentials.encode("utf-8"), expected
        ):
            raise HTTPException(
                401,
                "Требуется действительный Bearer-токен",
                {
                    "WWW-Authenticate": "Bearer",
                },
            )

    return check


def history_page(
    limit: Limit = 100,
    offset: Offset = 0,
    order: Literal["asc", "desc"] = "desc",
    start: AwareDatetime | None = None,
    end: AwareDatetime | None = None,
) -> Page:
    if start is not None and end is not None and start > end:
        raise HTTPException(422, "Начало диапазона должно быть не позднее окончания")
    return Page(limit, offset, order == "asc", start, end)


def routes(settings: Settings, monitor: Monitor, queries: DeviceQueries) -> APIRouter:
    router = APIRouter()
    webhook_auth = authorize(settings.webhook_token.get_secret_value())
    admin_auth = authorize(settings.admin_api_token.get_secret_value())
    admin = APIRouter(prefix="/api/v1/devices", dependencies=[Depends(admin_auth)])

    @router.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/health/ready")
    async def ready() -> dict[str, str]:
        if not await queries.ready():
            raise HTTPException(503, "Сервис недоступен")
        return {"status": "ok"}

    @router.post("/api/v1/power/", dependencies=[Depends(webhook_auth)])
    async def power(payload: ReadingBody, request: Request) -> PowerResponse:
        received_at: datetime = request.state.received_at
        result = await monitor.receive(Reading(**payload.model_dump()), received_at)
        return PowerResponse(
            device=result.device,
            state_changed=result.state_changed,
            notification_queued=result.notification_queued,
        )

    @admin.get("/")
    async def devices(limit: Limit = 100, offset: Offset = 0) -> Sequence[Device]:
        return await queries.list_devices(limit, offset)

    @admin.get("/{device_id}/")
    async def device(device_id: str) -> Device:
        result = await queries.get_device(device_id)
        if result is None:
            raise HTTPException(404, "Устройство не найдено")
        return result

    async def history(device_id: str, kind: History, page: Page) -> HistoryResponse:
        current = await device(device_id)
        records = await queries.history(current.id, kind, page)
        return HistoryResponse(items=records, limit=page.limit, offset=page.offset)

    @admin.get("/{device_id}/history/")
    async def telemetry(
        device_id: str, page: Annotated[Page, Depends(history_page)]
    ) -> HistoryResponse:
        return await history(device_id, History.TELEMETRY, page)

    @admin.get("/{device_id}/events/")
    async def events(
        device_id: str, page: Annotated[Page, Depends(history_page)]
    ) -> HistoryResponse:
        return await history(device_id, History.EVENTS, page)

    @admin.get("/{device_id}/outages/")
    async def outages(
        device_id: str, page: Annotated[Page, Depends(history_page)]
    ) -> HistoryResponse:
        return await history(device_id, History.OUTAGES, page)

    router.include_router(admin)
    return router
