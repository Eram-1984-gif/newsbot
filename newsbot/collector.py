"""Агент-сборщик: обходит RSS и поиск Google News, достаёт полный текст статьи."""
import calendar
import hashlib
import html
import json
import logging
import re
import time
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit

import feedparser
import httpx
import trafilatura

log = logging.getLogger("collector")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")  # как обычный браузер: иначе часть сайтов отдаёт пустую страницу


def _norm_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", ""))


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _get(url: str, max_seconds: float = 20, max_bytes: int = 5_000_000) -> bytes:
    """Скачивание с жёстким лимитом на ОБЩЕЕ время и размер (медленный сайт не повесит бота)."""
    start = time.monotonic()
    chunks, size = [], 0
    with httpx.stream("GET", url, headers={"User-Agent": UA}, timeout=10, follow_redirects=True) as r:
        r.raise_for_status()
        for chunk in r.iter_bytes():
            chunks.append(chunk)
            size += len(chunk)
            if size > max_bytes:
                break
            if time.monotonic() - start > max_seconds:
                raise TimeoutError(f"дольше {max_seconds:.0f} с")
    return b"".join(chunks)


BAD_IMG = ("google", "gstatic", ".svg", "logo", "favicon", "pixel", "1x1", "avatar")

# Фразы служебных блоков сайта (согласия, формы входа и регистрации), а не текста статьи.
# Если trafilatura извлекла их — она промахнулась мимо статьи (короткая новость, мало текста).
JUNK_MARKERS = (
    "даю согласие на обработку",
    "персональных данных в соответствии",
    "восстановление пароля",
    "восстановить пароль",
    "ссылка для восстановления",
    "загрузите новую фотографию",
    "форма обратной связи используется",
    "подтвердите, что вы не робот",
)


def _junk_hits(text: str) -> int:
    """Сколько РАЗНЫХ служебных фраз встретилось в тексте."""
    t = (text or "").lower()
    return sum(1 for m in JUNK_MARKERS if m in t)


# Ярлыки интерфейса, которые выкидываем из текста даже поодиночке
_STRIP_LINES = JUNK_MARKERS + ("краткий пересказ от риа",)


def _strip_junk(text: str) -> str:
    """Выкидывает строки служебных блоков. Текст, почти весь состоящий из мусора, обнуляет."""
    if not text:
        return ""
    if _junk_hits(text) >= 2:
        return ""
    keep = []
    for ln in text.splitlines():
        ln = ln.strip()
        low = ln.lower()
        if ln and not any(m in low for m in _STRIP_LINES):
            keep.append(ln)
    return "\n".join(keep)


def _good_image(url) -> bool:
    if not url or not url.startswith("http"):
        return False
    # У Коммерсанта нулевой ID изображения в SocialPics означает общую
    # заставку издания, а не фото статьи. Ненулевой ID сохраняет настоящее фото.
    if re.search(r"https?://[^/]*kommersant\.ru/SocialPics/\d+_49_0_", url, re.I):
        return False
    return not any(b in url.lower() for b in BAD_IMG)


def _entry_image(e) -> str | None:
    """Картинка из RSS: media:content, media:thumbnail, enclosure или <img> в анонсе."""
    cands = []
    for m in e.get("media_content", []) or []:
        if "image" in (m.get("medium", "") + m.get("type", "image")):
            cands.append(m.get("url"))
    cands += [m.get("url") for m in e.get("media_thumbnail", []) or []]
    cands += [en.get("href") for en in e.get("enclosures", []) or [] if "image" in en.get("type", "")]
    m = re.search(r'<img[^>]+src="([^"]+)"', e.get("summary", "") or "")
    if m:
        cands.append(html.unescape(m.group(1)))
    return next((c for c in cands if _good_image(c)), None)


def _feeds(cfg: dict):
    for url in cfg["sources"].get("rss", []) or []:
        yield url, urlsplit(url).netloc
    for q in cfg["sources"].get("google_news_queries", []) or []:
        lang = q.get("lang", "ru")
        gl = "RU" if lang == "ru" else "US"
        url = (f"https://news.google.com/rss/search?q={quote_plus(q['query'])}+when:1d"
               f"&hl={lang}&gl={gl}&ceid={gl}:{lang}")
        yield url, f"Google News: {q['query']}"


def collect(cfg: dict, db, report: dict | None = None) -> int:
    max_age = cfg["filter"]["max_age_hours"] * 3600
    added = 0
    for feed_url, source in _feeds(cfg):
        t0 = time.monotonic()
        metric = {"source": source, "status": "success", "entries": 0,
                  "added": 0, "with_rss_image": 0, "seconds": 0.0}
        if report is not None:
            report.setdefault("sources", []).append(metric)
        try:  # жёсткий лимит: зависший сайт не должен останавливать бота
            feed = feedparser.parse(_get(feed_url, max_seconds=20))
        except Exception as e:  # noqa: BLE001
            metric.update(status="error", error=f"{type(e).__name__}: {e}"[:300],
                          seconds=round(time.monotonic() - t0, 1))
            log.warning("Лента недоступна, пропускаю: %s (%s)", source, type(e).__name__)
            continue
        metric["entries"] = len(feed.entries)
        metric["seconds"] = round(time.monotonic() - t0, 1)
        if not feed.entries:
            metric["status"] = "empty"
        log.info("Лента %s: %d записей за %.1f с", source, len(feed.entries), time.monotonic() - t0)
        for e in feed.entries[:40]:
            link = e.get("link")
            title = _clean(e.get("title", ""))
            if not link or not title:
                continue
            tm = e.get("published_parsed") or e.get("updated_parsed")
            published = calendar.timegm(tm) if tm else time.time()
            if time.time() - published > max_age:
                continue
            item_id = hashlib.sha1(_norm_url(link).encode()).hexdigest()
            if db.exists(item_id):
                continue
            image = _entry_image(e)
            db.add({
                "id": item_id, "url": link, "title": title,
                "summary": _clean(e.get("summary", ""))[:600],
                "source": source, "published": published,
                "image": image,
            })
            added += 1
            metric["added"] += 1
            metric["with_rss_image"] += int(bool(image))
    log.info("Собрано новых материалов: %d", added)
    return added


def resolve_google_news(url: str) -> str:
    """Ссылка Google News → настоящий адрес статьи (иначе нет ни текста, ни фото)."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([^?/]+)", url)
    if not m:
        return url
    gid = m.group(1)
    try:
        page = _get(f"https://news.google.com/articles/{gid}", max_seconds=10).decode("utf-8", "replace")
        sig = re.search(r'data-n-a-sg="([^"]+)"', page).group(1)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page).group(1)
        req = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None,
                               None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
               gid, int(ts), sig]
        r = httpx.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                       data={"f.req": json.dumps([[["Fbv4je", json.dumps(req), None, "generic"]]])},
                       headers={"User-Agent": UA}, timeout=10)
        body = r.text.split("\n\n", 1)[1]
        real = json.loads(json.loads(body)[0][2])[1]
        if isinstance(real, str) and real.startswith("http"):
            log.info("Google News → %s", real)
            return real
    except Exception as e:  # noqa: BLE001
        log.info("Не удалось раскрыть ссылку Google News (%s)", type(e).__name__)
    return url


def _og(html_text: str, prop: str) -> str | None:
    for pat in (rf'<meta[^>]+(?:property|name)="{prop}"[^>]+content="([^"]+)"',
                rf'<meta[^>]+content="([^"]+)"[^>]+(?:property|name)="{prop}"'):
        m = re.search(pat, html_text, re.I)
        if m:
            return html.unescape(m.group(1))
    return None


_IMG_PROPS = ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src")


def _jsonld_image(page: str) -> str | None:
    """Картинка из JSON-LD разметки: "image": "url", ["url", …] или {"url": …}."""
    for m in re.finditer(r'"image"\s*:\s*(\[[^\]]*\]|\{[^}]*\}|"[^"]+")', page):
        val = m.group(1)
        if val.startswith('"'):
            return html.unescape(val.strip('"'))
        m2 = re.search(r'"url"\s*:\s*"([^"]+)"|"([^"]+)"', val)
        if m2:
            return html.unescape(m2.group(1) or m2.group(2))
    return None


def _find_image(page: str, base_url: str) -> str | None:
    """Главное фото статьи: og/twitter-мета, image_src, JSON-LD; относительные адреса доклеиваем."""
    cands = [_og(page, p) for p in _IMG_PROPS]
    m = re.search(r'<link[^>]+rel="image_src"[^>]+href="([^"]+)"', page, re.I)
    if m:
        cands.append(html.unescape(m.group(1)))
    cands.append(_jsonld_image(page))
    for c in cands:
        if not c:
            continue
        full = urljoin(base_url, c)
        if _good_image(full):
            return full
    return None


def download_image(url: str, max_bytes: int = 10_000_000) -> bytes | None:
    """Картинка байтами, чтобы Telegram не качал её сам: часть CDN режет запросы с зарубежных IP."""
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=15, follow_redirects=True)
        r.raise_for_status()
        if "image" not in r.headers.get("content-type", ""):
            return None
        if len(r.content) > max_bytes:
            log.info("Картинка больше %d МБ, пропускаю: %s", max_bytes // 1_000_000, url)
            return None
        return r.content
    except Exception as e:  # noqa: BLE001
        log.info("Не удалось скачать картинку %s: %s", url, e)
        return None


def fetch_article(url: str, fallback: str = "") -> dict:
    """Полный текст статьи + главное фото + видео (если это прямой mp4)."""
    url = resolve_google_news(url)
    out = {"text": fallback, "image": None, "video": None, "url": url}
    try:
        page = _get(url, max_seconds=20, max_bytes=3_000_000).decode("utf-8", errors="replace")
        if not page:
            return out
        text = trafilatura.extract(page, include_comments=False, include_tables=False)
        if _junk_hits(text) >= 2:
            # Вместо статьи схватились формы/согласия — повторная попытка в точном режиме
            alt = trafilatura.extract(page, include_comments=False, include_tables=False,
                                      favor_precision=True)
            if _junk_hits(alt) < _junk_hits(text):
                text = alt
        text = _strip_junk(text or "")
        if len(text) > 300:
            out["text"] = text[:8000]
        elif len(text) > len(out["text"]) + 40:
            # короткая, но настоящая статья — лучше, чем дубль анонса из RSS
            out["text"] = text
        img = _find_image(page, url)
        if img:
            out["image"] = img
        for prop in ("og:video:secure_url", "og:video:url", "og:video"):
            vid = _og(page, prop)
            if vid and vid.startswith("http") and vid.lower().split("?")[0].endswith(".mp4"):
                out["video"] = vid
                break
    except Exception as e:  # noqa: BLE001
        log.debug("Не удалось скачать %s: %s", url, e)
    return out
