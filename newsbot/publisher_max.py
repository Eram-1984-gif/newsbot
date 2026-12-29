"""Публикация в канал мессенджера MAX (VK) через MAX Bot API.

Включается, только если заданы MAX_BOT_TOKEN и MAX_CHAT_ID. Ошибка в MAX не мешает публикации в Telegram.
"""
import logging
import os
import re

import httpx

from .delivery import DeliveryUnknownError, pause_before_retry, safe_transport_error


log = logging.getLogger("max")
API_URL = os.environ.get("MAX_API_URL", "https://platform-api.max.ru")
ALLOWED = re.compile(r"</?(b|i|u|s|a|code|pre)(\s[^>]*)?>", re.I)


def _sanitize(text: str) -> str:
    return re.sub(r"<[^>]+>", lambda m: m.group(0) if ALLOWED.fullmatch(m.group(0)) else "", text)


class Max:
    def __init__(self):
        self.token = os.environ.get("MAX_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("MAX_CHAT_ID", "").strip()
        self.enabled = bool(self.token and self.chat_id)
        if not self.enabled:
            return
        self.http = httpx.Client(base_url=API_URL, timeout=30,
                                 headers={"Authorization": self.token})

    def _send(self, body: dict):
        for attempt in range(4):
            try:
                r = self.http.post("/messages", params={"chat_id": self.chat_id}, json=body)
            except httpx.RequestError as e:
                if safe_transport_error(e):
                    if attempt < 3:
                        pause_before_retry(attempt)
                        continue
                    raise RuntimeError(f"MAX: соединение не установлено после 4 попыток: {e}") from e
                raise DeliveryUnknownError(
                    f"MAX: результат неизвестен после {type(e).__name__}: {e}") from e
            if r.status_code == 429 and attempt < 3:
                pause_before_retry(attempt)
                continue
            if r.status_code >= 500:
                raise DeliveryUnknownError(
                    f"MAX {r.status_code}: исход запроса неизвестен: {r.text[:300]}")
            if r.status_code >= 400:
                raise RuntimeError(f"MAX {r.status_code}: {r.text[:300]}")
            try:
                data = r.json()
            except ValueError as e:
                raise DeliveryUnknownError("MAX: ответ не JSON, исход запроса неизвестен") from e
            return (data.get("message") or {}).get("body", {}).get("mid")
        raise RuntimeError("MAX: превышено число попыток")

    def publish(self, text: str, image: str | None = None):
        body = {"text": _sanitize(text)[:4000], "format": "html", "notify": True}
        if image:
            try:
                return self._send({**body, "attachments": [{"type": "image", "payload": {"url": image}}]})
            except DeliveryUnknownError:
                raise
            except RuntimeError as e:
                log.warning("MAX: фото не прошло (%s), отправляю текстом", e)
        return self._send(body)
