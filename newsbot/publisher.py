"""Агент-публикатор: отправка в канал через Telegram Bot API + алерты админу."""
import logging
import os
import re
import time

import httpx

from .collector import download_image

log = logging.getLogger("publisher")
API = "https://api.telegram.org/bot{token}/{method}"
ALLOWED = re.compile(r"</?(b|i|u|s|a|blockquote|code|pre)(\s[^>]*)?>", re.I)


def _sanitize(html_text: str) -> str:
    """Убирает теги, которые Telegram не понимает."""
    return re.sub(r"<[^>]+>", lambda m: m.group(0) if ALLOWED.fullmatch(m.group(0)) else "", html_text)


def _strip_all(html_text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_text)


class Telegram:
    def __init__(self):
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.channel = os.environ["TELEGRAM_CHANNEL_ID"]
        self.admin = os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or None
        self.http = httpx.Client(timeout=30)
        self.last_delivery = {"media": "text", "reason": ""}

    def _call(self, method: str, **params):
        for attempt in range(4):
            r = self.http.post(API.format(token=self.token, method=method), json=params)
            data = r.json()
            if data.get("ok"):
                return data["result"]
            if r.status_code == 429:  # слишком часто — ждём, сколько просит Telegram
                time.sleep(data.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            raise RuntimeError(f"Telegram {method}: {data.get('description')}")
        raise RuntimeError(f"Telegram {method}: превышено число попыток")

    def _call_upload(self, method: str, params: dict, field: str, blob: bytes, filename: str):
        """То же, что _call, но с файлом (multipart): Telegram получает фото, ничего не качая сам."""
        for attempt in range(4):
            r = self.http.post(API.format(token=self.token, method=method),
                               data=params, files={field: (filename, blob, "image/jpeg")})
            data = r.json()
            if data.get("ok"):
                return data["result"]
            if r.status_code == 429:
                time.sleep(data.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            raise RuntimeError(f"Telegram {method}: {data.get('description')}")
        raise RuntimeError(f"Telegram {method}: превышено число попыток")

    def _send_text(self, text: str, preview_url: str | None = None, reply_to: int | None = None) -> int:
        params = {"chat_id": self.channel, "text": text, "parse_mode": "HTML"}
        if preview_url:  # большая картинка над текстом через превью ссылки
            params["link_preview_options"] = {"url": preview_url, "prefer_large_media": True,
                                              "show_above_text": True}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to}
        try:
            return self._call("sendMessage", **params)["message_id"]
        except RuntimeError as e:
            if "parse entities" not in str(e):
                raise
            log.warning("Ошибка разметки, отправляю без форматирования")
            params.pop("parse_mode")
            params["text"] = _strip_all(text)
            return self._call("sendMessage", **params)["message_id"]

    def _send_photo(self, image: str, caption: str, parse: bool = True) -> int | None:
        """Фото с подписью. Сначала по ссылке; если Telegram не смог скачать — шлём байтами."""
        params = {"chat_id": self.channel, "caption": caption[:1024]}
        if parse:
            params["parse_mode"] = "HTML"
        try:
            return self._call("sendPhoto", photo=image, **params)["message_id"]
        except RuntimeError as e:
            if "Forbidden" in str(e) or "chat not found" in str(e):
                raise
            log.warning("sendPhoto по ссылке не прошёл (%s), качаю и отправляю байтами", e)
        blob = download_image(image)
        if not blob:
            return None
        try:
            return self._call_upload("sendPhoto", params, "photo", blob, "photo.jpg")["message_id"]
        except RuntimeError as e:
            if "Forbidden" in str(e) or "chat not found" in str(e):
                raise
            log.warning("sendPhoto байтами не прошёл (%s)", e)
            return None

    def publish(self, text: str, image: str | None = None, video: str | None = None) -> int:
        self.last_delivery = {"media": "text", "reason": ""}
        text = _sanitize(text)[:4000]
        plain = _strip_all(text)
        if len(plain) <= 1024:  # лимит подписи к медиа в Telegram
            if video:
                try:
                    msg = self._call("sendVideo", chat_id=self.channel, video=video,
                                     caption=text, parse_mode="HTML")
                    self.last_delivery = {"media": "video", "reason": ""}
                    return msg["message_id"]
                except RuntimeError as e:
                    if "Forbidden" in str(e) or "chat not found" in str(e):
                        raise
                    log.warning("sendVideo не прошёл (%s), пробую дальше", e)
            if image:
                mid = self._send_photo(image, text)
                if mid is not None:
                    self.last_delivery = {"media": "photo", "reason": ""}
                    return mid
                self.last_delivery = {
                    "media": "text_without_photo",
                    "reason": "Telegram не принял фото ни ссылкой, ни загрузкой байтами",
                }
            elif video:
                self.last_delivery = {"media": "text_without_video",
                                      "reason": "Telegram не принял видео"}
            return self._send_text(text)
        # Длинный пост не влезает в подпись к фото: фото с заголовком + полный текст ответом.
        if image:
            title = plain.strip().splitlines()[0].strip()[:1024] or "Новость"
            mid = self._send_photo(image, title, parse=False)
            if mid is not None:
                self.last_delivery = {"media": "photo", "reason": ""}
                try:
                    self._send_text(text, reply_to=mid)
                except RuntimeError as e:
                    log.warning("Полный текст не ушёл ответом на фото (%s), шлю отдельно", e)
                    self._send_text(text)
                return mid
            self.last_delivery = {
                "media": "text_without_photo",
                "reason": "Telegram не принял фото ни ссылкой, ни загрузкой байтами",
            }
        # Если фото уже не отправилось, не маскируем деградацию повторным превью ссылки.
        return self._send_text(text)

    def alert(self, text: str):
        if not self.admin:
            return
        try:
            self._call("sendMessage", chat_id=self.admin, text=f"⚠️ NewsBot: {text}"[:4000])
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось отправить алерт: %s", e)
