"""
channel_reader.py — scraping https://t.me/s/{channel}
Парсинг только на stdlib (re + html), HTTP через httpx. Без beautifulsoup/telethon.

Изменения:
  - Парсер режет страницу на блоки сообщений по data-post и разбирает каждый блок.
    Раньше data-post искался по username в нижнем регистре, и посты каналов
    с заглавными буквами в имени (напр. RBC_news) молча терялись.
  - Текст берётся из js-message_text, а не из превью ответа (reply).
  - Удалены get_telethon_client / _DummyClient и неиспользуемый параметр client.
"""
import asyncio
import html as html_stdlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Optional

import httpx

from config import settings

logger = logging.getLogger(__name__)

TG_URL = "https://t.me/s/{username}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/121.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


@dataclass
class Post:
    id: int
    channel: str
    channel_title: str
    text: str
    date: datetime
    url: str


# ── Regex-парсер ─────────────────────────────────────────────────

# Открывающий тег сообщения: <div class="tgme_widget_message ..." data-post="chan/123" ...>
_MSG_OPEN_RE = re.compile(r'<div\b[^>]*\bdata-post="([^"/]+)/(\d+)"[^>]*>', re.I)
_MSG_CLASS_RE = re.compile(r'class="(?:[^"]*\s)?tgme_widget_message(?:\s[^"]*)?"', re.I)

# Основной текст поста (у превью ответа класс js-message_reply_text — он не подходит)
_TEXT_MAIN_RE = re.compile(
    r'<div[^>]*class="[^"]*\bjs-message_text\b[^"]*"[^>]*>(.*?)</div>', re.S | re.I
)
_TEXT_ANY_RE = re.compile(
    r'<div[^>]*class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S | re.I
)

_TIME_RE = re.compile(
    r'tgme_widget_message_date[^>]*>\s*<time[^>]*\bdatetime="([^"]+)"', re.S | re.I
)
_TIME_ANY_RE = re.compile(r'<time[^>]*\bdatetime="([^"]+)"', re.I)

_TITLE_RE = re.compile(
    r'class="tgme_channel_info_header_title[^"]*"[^>]*>\s*<span[^>]*>([^<]+)</span>'
)
_TITLE_FALLBACK_RE = re.compile(r"<title>([^<]+)</title>")


def _strip_tags(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return html_stdlib.unescape(s).strip()


def _parse_dt(iso: str) -> datetime:
    try:
        return datetime.fromisoformat(iso).astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _channel_title(html: str, username: str) -> str:
    m = _TITLE_RE.search(html) or _TITLE_FALLBACK_RE.search(html)
    return html_stdlib.unescape(m.group(1).strip()) if m else username


def _scrape(html: str, username: str) -> list[Post]:
    channel_title = _channel_title(html, username)

    starts: list[tuple[int, str, int]] = []
    for m in _MSG_OPEN_RE.finditer(html):
        if _MSG_CLASS_RE.search(m.group(0)):
            starts.append((m.start(), m.group(1), int(m.group(2))))

    if not starts:
        logger.debug("@%s: no messages found", username)
        return []

    posts: list[Post] = []
    seen_ids: set[int] = set()

    for n, (pos, chan, post_id) in enumerate(starts):
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)

        end = starts[n + 1][0] if n + 1 < len(starts) else len(html)
        block = html[pos:end]

        text_m = _TEXT_MAIN_RE.search(block) or _TEXT_ANY_RE.search(block)
        if not text_m:
            continue  # пост без текста (только медиа)
        text = _strip_tags(text_m.group(1))
        if not text:
            continue

        dt_m = _TIME_RE.search(block) or _TIME_ANY_RE.search(block)
        post_date = _parse_dt(dt_m.group(1)) if dt_m else datetime.now(timezone.utc)

        posts.append(Post(
            id=post_id,
            channel=username,
            channel_title=channel_title,
            text=text[:1000],
            date=post_date,
            # регистр в URL берём из самой страницы
            url=f"https://t.me/{chan}/{post_id}",
        ))

    logger.debug("@%s: scraped %d posts", username, len(posts))
    return posts


# ── Public API ────────────────────────────────────────────────────

async def fetch_channel_posts(
    channel_username: str,
    limit: int = 20,
    since_hours: Optional[float] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> list[Post]:
    url = TG_URL.format(username=channel_username)
    min_date = (
        datetime.now(timezone.utc) - timedelta(hours=since_hours)
        if since_hours else None
    )
    own = http_client is None
    if own:
        http_client = httpx.AsyncClient(timeout=20.0, follow_redirects=True)
    try:
        resp = await http_client.get(url, headers=HEADERS)
        if resp.status_code == 200:
            posts = _scrape(resp.text, channel_username)
        elif resp.status_code == 404:
            logger.warning("@%s: канал не найден (404)", channel_username)
            return []
        else:
            logger.warning("@%s: HTTP %d", channel_username, resp.status_code)
            return []
    except httpx.RequestError as e:
        logger.warning("@%s: сетевая ошибка: %s", channel_username, e)
        return []
    finally:
        if own:
            await http_client.aclose()

    if min_date:
        posts = [p for p in posts if p.date >= min_date]
    posts.sort(key=lambda p: p.date, reverse=True)
    return posts[:limit]


async def fetch_all_user_channels(
    channels: list[str],
    limit_per_channel: Optional[int] = None,
    since_hours: Optional[float] = None,
) -> list[Post]:
    limit = limit_per_channel or settings.POSTS_PER_CHANNEL
    all_posts: list[Post] = []
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as http:
        for ch in channels:
            posts = await fetch_channel_posts(
                ch, limit=limit, since_hours=since_hours, http_client=http
            )
            all_posts.extend(posts)
            logger.info("Fetched %d posts from @%s", len(posts), ch)
            await asyncio.sleep(0.4)
    all_posts.sort(key=lambda p: p.date, reverse=True)
    return all_posts
