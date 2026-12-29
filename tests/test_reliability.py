import sys
import time
from unittest.mock import Mock

import httpx
import pytest

import newsbot.main as main_module
from newsbot.agents import Agents
from newsbot.db import DB
from newsbot.llm import GigaChat, _ssl_context
from newsbot.delivery import DeliveryUnknownError
from newsbot.publisher import Telegram
from newsbot.publisher_max import Max


def test_missing_certificate_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("newsbot.llm.CA_FILE", str(tmp_path / "missing.cer"))
    with pytest.raises(RuntimeError, match="Проверка TLS не отключается"):
        _ssl_context()


def test_once_mode_reraises_cycle_error(monkeypatch):
    class FakeAgents:
        def __init__(self, cfg):
            pass

    class FakeTelegram:
        def alert(self, text):
            pass

    class FakeMax:
        enabled = False

    monkeypatch.setattr(main_module, "load_dotenv", lambda: None)
    monkeypatch.setattr(main_module, "DB", lambda: object())
    monkeypatch.setattr(main_module, "Agents", FakeAgents)
    monkeypatch.setattr(main_module, "Telegram", FakeTelegram)
    monkeypatch.setattr(main_module, "Max", FakeMax)

    def fail_cycle(*args):
        raise RuntimeError("cycle failed")

    monkeypatch.setattr(main_module, "run_cycle", fail_cycle)
    monkeypatch.setattr(sys, "argv", ["newsbot", "--once"])
    with pytest.raises(RuntimeError, match="cycle failed"):
        main_module.main()


def test_network_error_does_not_split_batch_into_many_requests():
    class NetworkLLM:
        calls = 0

        def chat(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("network down")

    agent = Agents.__new__(Agents)
    agent.ch = {"topic": "Новости", "audience": "читатели"}
    agent.llm = NetworkLLM()
    items = [{"title": str(i), "summary": "", "source": "test", "id": i} for i in range(4)]
    with pytest.raises(RuntimeError, match="network down"):
        agent.analyze(items, [])
    assert agent.llm.calls == 1


def bare_gigachat():
    client = GigaChat.__new__(GigaChat)
    client.model = "test-model"
    client.max_tokens = 100
    client._token = "test-token"
    client._exp = time.time() + 3600
    client.http = Mock()
    return client


def successful_chat_response():
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": "  готово  "}}]},
        request=httpx.Request("POST", "https://api.giga.chat/v1/chat/completions"),
    )


def test_gigachat_retries_remote_disconnect_and_recovers(monkeypatch):
    client = bare_gigachat()
    client.http.post.side_effect = [
        httpx.RemoteProtocolError("Server disconnected without sending a response"),
        successful_chat_response(),
    ]
    sleeps = []
    monkeypatch.setattr("newsbot.llm.time.sleep", sleeps.append)

    assert client.chat("system", "user") == "готово"
    assert client.http.post.call_count == 2
    assert sleeps == [5]


def test_gigachat_stops_after_five_network_errors(monkeypatch):
    client = bare_gigachat()
    client.http.post.side_effect = httpx.RemoteProtocolError("server disconnected")
    sleeps = []
    monkeypatch.setattr("newsbot.llm.time.sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="сетевая ошибка после 5 попыток"):
        client.chat("system", "user")
    assert client.http.post.call_count == 5
    assert sleeps == [5, 10, 15, 20]


def test_db_indexes_and_periodic_vacuum(tmp_path):
    db = DB(str(tmp_path / "state.db"))
    indexes = {row[1] for row in db.conn.execute("PRAGMA index_list(items)")}
    assert {"idx_items_status_published", "idx_items_published_at", "idx_items_created"} <= indexes
    db.cleanup()
    assert float(db.kv_get("last_vacuum")) <= time.time()


def bare_telegram_http():
    tg = Telegram.__new__(Telegram)
    tg.token = "test-token"
    tg.channel = "@channel"
    tg.admin = None
    tg.http = Mock()
    return tg


def telegram_response(status=200, body=None):
    return httpx.Response(
        status,
        json=body if body is not None else {"ok": True, "result": {"message_id": 10}},
        request=httpx.Request("POST", "https://api.telegram.org/test"),
    )


def test_telegram_retries_connection_failure_with_backoff(monkeypatch):
    tg = bare_telegram_http()
    tg.http.post.side_effect = [
        httpx.ConnectError("offline"), telegram_response(),
    ]
    sleeps = []
    monkeypatch.setattr("newsbot.delivery.time.sleep", sleeps.append)
    monkeypatch.setattr("newsbot.delivery.random.uniform", lambda a, b: 0)

    assert tg._call("sendMessage", text="test") == {"message_id": 10}
    assert tg.http.post.call_count == 2
    assert sleeps == [1]


def test_telegram_read_timeout_is_unknown_and_is_not_retried(monkeypatch):
    tg = bare_telegram_http()
    tg.http.post.side_effect = httpx.ReadTimeout("response lost")
    sleeps = []
    monkeypatch.setattr("newsbot.delivery.time.sleep", sleeps.append)

    with pytest.raises(DeliveryUnknownError, match="результат неизвестен"):
        tg._call("sendMessage", text="test")
    assert tg.http.post.call_count == 1
    assert sleeps == []


def test_telegram_429_uses_retry_after(monkeypatch):
    tg = bare_telegram_http()
    tg.http.post.side_effect = [
        telegram_response(429, {"ok": False, "parameters": {"retry_after": 3}}),
        telegram_response(),
    ]
    sleeps = []
    monkeypatch.setattr("newsbot.delivery.time.sleep", sleeps.append)

    assert tg._call("sendMessage", text="test")["message_id"] == 10
    assert sleeps == [4]


def test_unknown_video_result_never_falls_back_to_another_post():
    tg = bare_telegram_http()
    tg._call = Mock(side_effect=DeliveryUnknownError("response lost"))
    tg._send_text = Mock()

    with pytest.raises(DeliveryUnknownError):
        tg.publish("Новость", video="https://cdn.example/video.mp4")
    tg._send_text.assert_not_called()


def test_max_unknown_photo_result_never_sends_text_copy():
    mx = Max.__new__(Max)
    mx._send = Mock(side_effect=DeliveryUnknownError("response lost"))

    with pytest.raises(DeliveryUnknownError):
        mx.publish("Новость", image="https://cdn.example/photo.jpg")
    assert mx._send.call_count == 1


def test_db_has_independent_max_delivery_columns(tmp_path):
    db = DB(str(tmp_path / "delivery.db"))
    columns = {row[1] for row in db.conn.execute("PRAGMA table_info(items)")}
    assert {"max_message_id", "max_status", "max_reason"} <= columns
