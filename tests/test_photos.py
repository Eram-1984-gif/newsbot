"""Тесты: поиск главного фото статьи и гарантированная отправка фото в канал."""
from unittest.mock import Mock

import pytest

from newsbot.collector import _find_image, download_image
from newsbot import publisher
from newsbot.publisher import Telegram


# ---------- поиск картинки на странице ----------

def test_find_image_reads_twitter_meta_and_resolves_relative_url():
    page = '<meta name="twitter:image:src" content="/img/pic.jpg">'
    assert _find_image(page, "https://example.com/news/1") == "https://example.com/img/pic.jpg"


def test_find_image_skips_service_images_and_falls_to_jsonld():
    page = ('<meta property="og:image" content="https://example.com/logo_big.png">'
            '<script type="application/ld+json">{"@type":"NewsArticle",'
            '"image": "https://cdn.example.com/article.jpg"}</script>')
    assert _find_image(page, "https://example.com/n") == "https://cdn.example.com/article.jpg"


def test_find_image_reads_jsonld_list():
    page = '{"image": ["https://cdn.example.com/first.jpg", "https://cdn.example.com/second.jpg"]}'
    assert _find_image(page, "https://example.com/n") == "https://cdn.example.com/first.jpg"


def test_find_image_returns_none_without_candidates():
    assert _find_image("<html><body>просто текст</body></html>", "https://example.com") is None


def test_download_image_rejects_non_image(monkeypatch):
    resp = Mock()
    resp.headers = {"content-type": "text/html"}
    resp.content = b"<html></html>"
    resp.raise_for_status = lambda: None
    import newsbot.collector as collector
    monkeypatch.setattr(collector.httpx, "get", lambda *a, **kw: resp)
    assert download_image("https://example.com/fake.jpg") is None


# ---------- отправка фото ----------

class FakeHTTP:
    """Отвечает как Telegram API: по ссылке фото «не скачалось», байтами — ок."""

    def __init__(self):
        self.calls = []

    def post(self, url, json=None, data=None, files=None):
        self.calls.append({"url": url, "json": json, "data": data, "files": files})
        if files is None and "sendPhoto" in url:
            return FakeResp({"ok": False, "description": "failed to get HTTP URL content"})
        return FakeResp({"ok": True, "result": {"message_id": 42}})


class FakeResp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def tg_stub():
    tg = Telegram.__new__(Telegram)
    tg.token = "t"
    tg.channel = "@chan"
    tg.admin = None
    tg.http = FakeHTTP()
    return tg


def test_photo_falls_back_to_uploaded_bytes(monkeypatch):
    monkeypatch.setattr(publisher, "download_image", lambda url: b"\xff\xd8fake-jpeg")
    tg = tg_stub()
    mid = tg.publish("Короткая новость", image="https://cdn.example.com/a.jpg")
    assert mid == 42
    uploads = [c for c in tg.http.calls if c["files"]]
    assert uploads, "ожидали повторную отправку фото байтами"
    assert uploads[0]["files"]["photo"][1] == b"\xff\xd8fake-jpeg"


def test_long_post_goes_as_photo_plus_reply(monkeypatch):
    monkeypatch.setattr(publisher, "download_image", lambda url: b"\xff\xd8fake-jpeg")
    tg = tg_stub()
    long_text = "<b>Заголовок новости</b>\n" + "текст " * 300
    mid = tg.publish(long_text, image="https://cdn.example.com/a.jpg")
    assert mid == 42
    photos = [c for c in tg.http.calls if "sendPhoto" in c["url"]]
    replies = [c for c in tg.http.calls
               if "sendMessage" in c["url"] and c["json"].get("reply_parameters")]
    assert photos, "фото должно уйти"
    assert replies, "полный текст должен уйти ответом на фото"
    assert replies[0]["json"]["reply_parameters"]["message_id"] == 42


def test_photo_failure_still_sends_text(monkeypatch):
    monkeypatch.setattr(publisher, "download_image", lambda url: None)
    tg = tg_stub()
    mid = tg.publish("Короткая новость", image="https://cdn.example.com/a.jpg")
    assert mid == 42
    texts = [c for c in tg.http.calls if "sendMessage" in c["url"]]
    assert texts, "если фото не ушло совсем, текст всё равно обязан выйти"


def test_forbidden_is_not_swallowed(monkeypatch):
    class ForbiddenHTTP(FakeHTTP):
        def post(self, url, json=None, data=None, files=None):
            return FakeResp({"ok": False, "description": "Forbidden: bot was blocked"})

    tg = tg_stub()
    tg.http = ForbiddenHTTP()
    with pytest.raises(RuntimeError, match="Forbidden"):
        tg.publish("Новость", image="https://cdn.example.com/a.jpg")
