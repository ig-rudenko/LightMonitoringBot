import asyncio

import httpx

from app.application.ports import Delivery


class Telegram:
    def __init__(self, client: httpx.AsyncClient, token: str, request_timeout: float) -> None:
        self.client = client
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.request_timeout = request_timeout

    async def send(self, recipient: str, message: str) -> Delivery:
        chat_id, _, topic = recipient.partition(":")
        payload: dict[str, int | str] = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}
        if topic:
            payload["message_thread_id"] = int(topic)
        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self.client.post(self.url, json=payload)
        except httpx.ProxyError:
            return Delivery("proxy_error", retryable=True)
        except httpx.TimeoutException, TimeoutError:
            return Delivery("telegram_timeout", retryable=True)
        except httpx.RequestError:
            return Delivery("telegram_network_error", retryable=True)

        try:
            body = response.json()
        except ValueError, UnicodeError:
            body = None

        if isinstance(body, dict):
            if response.is_success and body.get("ok") is True:
                return Delivery()
            error_code = body.get("error_code")
            parameters = body.get("parameters")
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        else:
            error_code = retry_after = None

        status = response.status_code
        if status == 429 or error_code == 429:
            if type(retry_after) is not int:
                header = response.headers.get("Retry-After", "")
                retry_after = (
                    int(header)
                    if header.isascii() and header.isdecimal() and len(header) <= 10
                    else 0
                )
            return Delivery(
                "telegram_rate_limited",
                retryable=True,
                retry_after=max(0, min(retry_after, 2**31 - 1)),
            )

        if type(error_code) is int and 400 <= error_code <= 599 and response.is_success:
            status = error_code
        if status in {408, 425} or 500 <= status < 600:
            return Delivery(f"telegram_http_{status}", retryable=True)
        if 400 <= status < 500 or response.is_redirect:
            return Delivery(f"telegram_http_{status}")
        return Delivery("telegram_invalid_response", retryable=True)
