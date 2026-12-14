import json

from newsbot.agents import Agents
from newsbot.template import build_post, lead


class FakeLLM:
    def __init__(self, response="ok"):
        self.response = response
        self.calls = []

    def chat(self, system, user, temperature=0.4):
        self.calls.append({"system": system, "user": user, "temperature": temperature})
        return self.response


def make_agents(level="detailed", response="ok"):
    agent = Agents.__new__(Agents)
    agent.cfg = {
        "channel": {
            "topic": "Главные новости",
            "audience": "читатели",
            "language": "русский",
            "style": "нейтрально, один хэштег",
            "signature": "",
        },
        "content": {"detail_level": level, "target_chars": 2800, "max_chars": 3500},
    }
    agent.ch = agent.cfg["channel"]
    agent.llm = FakeLLM(response)
    return agent


def test_detailed_prompt_contains_useful_news_sections():
    agent = make_agents()
    agent.write({"title": "Заголовок", "url": "https://example.com/news"}, "Полный текст источника")
    prompt = agent.llm.calls[0]["system"]
    for section in ("Что произошло", "Детали", "Контекст", "Почему это важно", "Что дальше"):
        assert section in prompt
    assert "2800 символов" in prompt
    assert "без прогнозов" in prompt
    assert "не дополняй его домыслами" in prompt


def test_review_uses_configured_length_limit():
    response = json.dumps({"approved": True, "issues": "", "post": "готово"})
    agent = make_agents(response=response)
    result = agent.review("черновик", "источник")
    assert result["approved"] is True
    assert "до 3500 символов" in agent.llm.calls[0]["system"]


def test_concise_mode_remains_available():
    agent = make_agents(level="concise")
    agent.write({"title": "Заголовок", "url": "https://example.com/news"}, "Текст")
    assert "2–4 коротких абзаца" in agent.llm.calls[0]["system"]


def test_template_detailed_mode_contains_more_source_facts():
    article = " ".join(f"Подтверждённое предложение номер {i} содержит детали события." for i in range(20))
    item = {"title": "Важное событие", "url": "https://example.com/news?a=1&b=2"}
    post = build_post(item, article, content={"detail_level": "detailed", "max_chars": 3500})
    assert "<b>Подробности</b>" in post
    assert "номер 5" in post
    assert "a=1&amp;b=2" in post
    assert len(post) > 900


def test_lead_respects_limit_and_short_text():
    assert lead("Короткий текст.", limit=100) == "Короткий текст."
    result = lead(" ".join(f"Предложение {i} содержит подробности." for i in range(20)),
                  limit=300, min_length=180)
    assert len(result) <= 300
    assert result.endswith(".")


# ---------- защита от служебного мусора вместо текста статьи ----------
from pathlib import Path

from newsbot import collector

FIXTURES = Path(__file__).parent / "fixtures"


def _fake_get_factory(page_bytes):
    def fake_get(url, max_seconds=20, max_bytes=5_000_000):
        return page_bytes
    return fake_get


def test_fetch_article_rejects_site_chrome_junk(monkeypatch):
    """Короткая новость РИА: trafilatura хватала формы/согласия вместо текста."""
    page = (FIXTURES / "ria_junk_page.html").read_bytes()
    monkeypatch.setattr(collector, "_get", _fake_get_factory(page))
    fallback = "ПВО сбила еще пять беспилотников, летевших на Москву. Короткий анонс из RSS."
    art = collector.fetch_article("https://ria.ru/20261213/pvo-2138154574.html", fallback=fallback)
    assert collector._junk_hits(art["text"]) == 0
    assert "Восстановление пароля" not in art["text"]
    assert "персональных данных" not in art["text"]


def test_fetch_article_keeps_normal_text(monkeypatch):
    """Обычная статья РИА: реальный текст должен сохраниться."""
    page = (FIXTURES / "ria_normal_page.html").read_bytes()
    monkeypatch.setattr(collector, "_get", _fake_get_factory(page))
    art = collector.fetch_article("https://ria.ru/20261213/peskov-2138155491.html", fallback="анонс")
    assert "саммите G20" in art["text"]
    assert len(art["text"]) > 300


def test_strip_junk_removes_service_lines_keeps_prose():
    text = "Мэр сообщил о сбитых беспилотниках.\nВосстановление пароля\nПочта\nПодробности позже."
    cleaned = collector._strip_junk(text)
    assert "Восстановление пароля" not in cleaned
    assert "беспилотниках" in cleaned
    assert collector._strip_junk("") == ""
    junk = "Даю согласие на обработку персональных данных.\nВосстановление пароля\nЗарегистрироваться"
    assert collector._strip_junk(junk) == ""
