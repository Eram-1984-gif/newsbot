"""Машиночитаемые отчёты цикла и фактический результат доставки медиа."""
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

from newsbot import collector, publisher
from newsbot.collector import collect
from newsbot.db import DB
from newsbot.main import assess_media, finish_cycle_report, run_cycle
from newsbot.delivery import DeliveryUnknownError
from newsbot.publisher import Telegram


class FakeCollectorDB:
    def __init__(self):
        self.items = []

    def exists(self, item_id):
        return any(it["id"] == item_id for it in self.items)

    def add(self, item):
        self.items.append(item)


def collector_cfg(urls):
    return {
        "sources": {"rss": urls, "google_news_queries": []},
        "filter": {"max_age_hours": 24},
    }


def test_collect_reports_source_metrics_and_error(monkeypatch):
    entry = {
        "link": "https://ok.example/news/1",
        "title": "Новость",
        "summary": "Анонс",
        "published_parsed": time.gmtime(),
        "media_content": [{"url": "https://cdn.example/news.jpg", "type": "image/jpeg"}],
    }
    monkeypatch.setattr(
        collector,
        "_get",
        lambda url, **kwargs: (_ for _ in ()).throw(RuntimeError("временно недоступен"))
        if "broken.example" in url else b"<rss/>",
    )
    monkeypatch.setattr(
        collector.feedparser,
        "parse",
        lambda raw: SimpleNamespace(entries=[entry]),
    )
    db = FakeCollectorDB()
    report = {"sources": []}

    added = collect(
        collector_cfg(["https://ok.example/rss", "https://broken.example/rss"]),
        db,
        report=report,
    )

    assert added == 1
    assert len(db.items) == 1
    ok, broken = report["sources"]
    assert ok["status"] == "success"
    assert ok["entries"] == 1
    assert ok["added"] == 1
    assert ok["with_rss_image"] == 1
    assert broken["status"] == "error"
    assert broken["entries"] == 0
    assert "RuntimeError: временно недоступен" in broken["error"]


def test_collect_marks_empty_feed(monkeypatch):
    monkeypatch.setattr(collector, "_get", lambda *args, **kwargs: b"<rss/>")
    monkeypatch.setattr(
        collector.feedparser, "parse", lambda raw: SimpleNamespace(entries=[])
    )
    report = {"sources": []}

    assert collect(collector_cfg(["https://empty.example/rss"]), FakeCollectorDB(), report) == 0
    assert report["sources"][0]["status"] == "empty"


def test_assess_media_distinguishes_missing_source_and_telegram_failure():
    status, reason, degraded = assess_media(None, None, True, {"media": "text"})
    assert (status, degraded) == ("text", True)
    assert "фото не найдено" in reason

    status, reason, degraded = assess_media(
        "https://cdn.example/news.jpg",
        None,
        True,
        {"media": "text_without_photo"},
    )
    assert (status, degraded) == ("text_without_photo", True)
    assert "без запрошенного фото" in reason


def test_assess_media_accepts_actual_photo_and_disabled_photos():
    assert assess_media("image", None, True, {"media": "photo"}) == ("photo", "", False)
    status, reason, degraded = assess_media(None, None, False, {"media": "text"})
    assert (status, degraded) == ("photos_disabled", False)
    assert "отключено" in reason


def test_finish_cycle_report_marks_degraded_and_persists_json(tmp_path):
    db = DB(str(tmp_path / "report.db"))
    report = {
        "status": "success",
        "sources": [{"source": "broken.example", "status": "error", "entries": 0,
                     "error": "RuntimeError: timeout"}],
        "publications": [{"source": "ok.example", "degraded": True,
                          "media_reason": "фото не найдено ни в статье, ни в RSS"}],
        "degraded_reasons": [],
    }

    result = finish_cycle_report(db, report)

    assert result["status"] == "degraded"
    assert len(result["degraded_reasons"]) == 3
    assert "все ленты вернули ноль записей" in result["degraded_reasons"]
    saved = json.loads(db.kv_get("last_cycle_report"))
    assert saved["status"] == "degraded"
    assert saved["finished_at"] == result["finished_at"]
    assert saved["publications"][0]["degraded"] is True


def test_finish_cycle_report_stays_successful_with_healthy_sources(tmp_path):
    db = DB(str(tmp_path / "success.db"))
    report = {
        "sources": [{"source": "ok.example", "status": "success", "entries": 3}],
        "publications": [],
    }

    result = finish_cycle_report(db, report)

    assert result["status"] == "success"
    assert result["degraded_reasons"] == []
    assert json.loads(db.kv_get("last_cycle_report"))["status"] == "success"


def bare_telegram():
    tg = Telegram.__new__(Telegram)
    tg.token = "test"
    tg.channel = "@channel"
    tg.admin = None
    return tg


def test_publisher_records_photo_fallback(monkeypatch):
    tg = bare_telegram()
    monkeypatch.setattr(tg, "_call", lambda *args, **kwargs: {"message_id": 42})

    assert tg.publish("Новость", image="https://cdn.example/news.jpg") == 42
    assert tg.last_delivery == {"media": "photo", "reason": ""}


def test_failed_long_photo_does_not_retry_as_link_preview(monkeypatch):
    tg = bare_telegram()
    send_text = Mock(return_value=42)
    monkeypatch.setattr(tg, "_send_photo", lambda *args, **kwargs: None)
    monkeypatch.setattr(tg, "_send_text", send_text)
    monkeypatch.setattr(publisher, "download_image", lambda url: None)
    long_text = "Заголовок\n" + "текст " * 300

    assert tg.publish(long_text, image="https://cdn.example/news.jpg") == 42
    assert tg.last_delivery["media"] == "text_without_photo"
    assert send_text.call_count == 1
    assert "preview_url" not in send_text.call_args.kwargs


def test_db_adds_media_columns_to_legacy_database(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE items(
            id TEXT PRIMARY KEY, url TEXT, title TEXT, summary TEXT, source TEXT,
            published REAL, created REAL, status TEXT, score REAL, reason TEXT,
            post TEXT, published_at REAL, message_id INTEGER
        )"""
    )
    conn.commit()
    conn.close()

    db = DB(str(path))
    columns = {row[1] for row in db.conn.execute("PRAGMA table_info(items)")}
    assert {"image", "media_status", "media_reason",
            "max_message_id", "max_status", "max_reason"} <= columns


def test_operational_errors_are_included_in_final_report(tmp_path):
    db = DB(str(tmp_path / "errors.db"))
    report = {"sources": [], "publications": [], "errors": ["погода: timeout"]}

    result = finish_cycle_report(db, report)

    assert result["status"] == "degraded"
    assert result["degraded_reasons"] == ["погода: timeout"]


def test_unknown_telegram_result_leaves_approved_queue_without_item(monkeypatch, tmp_path):
    db = DB(str(tmp_path / "unknown.db"))
    item = {
        "id": "item-1", "url": "https://example.com/news", "title": "Важная новость",
        "summary": "Кратко", "source": "example", "published": time.time(),
        "image": None,
    }
    db.add(item)
    db.update(item["id"], status="approved", reason="шаблон", score=9)
    cfg = {
        "schedule": {"quiet_hours": [0, 0], "timezone": "Europe/Moscow",
                     "max_posts_per_day": 5, "max_posts_per_run": 1,
                     "min_minutes_between_posts": 0},
        "filter": {"min_score": 5, "max_age_hours": 24},
        "refusals": {"mode": "template"},
        "channel": {"signature": ""},
        "media": {"photos": True, "videos": True},
        "weather": {"enabled": False},
    }

    class UnknownTelegram:
        last_delivery = {"media": "text", "reason": ""}

        def publish(self, *args, **kwargs):
            raise DeliveryUnknownError("ответ потерян")

        def alert(self, text):
            pass

    monkeypatch.setattr("newsbot.main.collect", lambda *args, **kwargs: None)
    monkeypatch.setattr("newsbot.main.fetch_article", lambda *args, **kwargs: {
        "url": item["url"], "text": "Текст источника", "image": None, "video": None,
    })
    monkeypatch.setattr("newsbot.main.template.rubric", lambda title: True)
    monkeypatch.setattr("newsbot.main.template.is_repeat", lambda *args: False)
    monkeypatch.setattr("newsbot.main.template.build_post", lambda *args, **kwargs: "Пост")

    report = run_cycle(cfg, db, object(), UnknownTelegram())

    saved = db.by_status("delivery_unknown")[0]
    assert saved["id"] == item["id"]
    assert "сверка" in saved["reason"]
    assert db.by_status("approved") == []
    assert report["status"] == "degraded"
    assert "ответ потерян" in report["degraded_reasons"][0]
