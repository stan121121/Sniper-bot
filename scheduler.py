"""
scheduler.py — тик каждую минуту + сборка и отправка дайджеста.

Изменения:
  - tick() больше не блокируется на сборке дайджестов: рассылка уходит в фоновую
    задачу (с ограничением параллелизма), поэтому APScheduler не пропускает минуты.
  - tick() помнит последнюю обработанную минуту и «догоняет» пропущенные
    (лаг event loop, рестарт) — расписание не теряется и не срабатывает дважды.
  - Окно выборки постов считается от последнего успешного дайджеста пользователя.
  - Посты помечаются seen ТОЛЬКО после успешной доставки и только если LLM их
    действительно обработала (summarize_posts → consumed).
  - Пустой результат помечает обработанные посты seen — они не гоняются через LLM повторно.
  - send_user_digest возвращает DigestResult; для ручного /digest можно получить
    ответ «новых постов нет».
  - Один дайджест на пользователя одновременно (asyncio.Lock).
  - Отправка: retry при flood-control, откат на plain text при ошибке HTML-разметки,
    деактивация пользователя при блокировке бота.
"""
import asyncio
import html as html_lib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import LinkPreviewOptions

from channel_reader import Post, fetch_all_user_channels
from config import settings
from database import Database
from summarizer import SummaryResult, format_digest_message, summarize_posts

logger = logging.getLogger(__name__)

_TZ = ZoneInfo(settings.TIMEZONE)
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

_background_tasks: set[asyncio.Task] = set()
_user_locks: dict[int, asyncio.Lock] = {}
_last_tick_utc: Optional[datetime] = None


@dataclass
class DigestResult:
    # sent        — дайджест доставлен
    # error       — пользователю доставлено сообщение об ошибке LLM
    # empty       — нечего отправлять
    # no_channels — у пользователя нет каналов
    # busy        — дайджест для пользователя уже собирается
    # blocked     — пользователь заблокировал бота
    # failed      — не удалось доставить ни одного сообщения
    status: str
    items: int = 0


# ── Фоновые задачи ───────────────────────────────────────────────

def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)  # ссылка, чтобы задачу не собрал GC
    task.add_done_callback(_background_tasks.discard)
    return task


async def cancel_background_tasks():
    tasks = list(_background_tasks)
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# ── Планировщик ──────────────────────────────────────────────────

async def tick(bot: Bot, db: Database):
    """Каждую минуту: проверяем, у кого сейчас (или в недавно пропущенные минуты) время дайджеста."""
    global _last_tick_utc

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    if _last_tick_utc is None:
        # Первый тик после старта: заодно захватываем предыдущую минуту,
        # на случай если рестарт пришёлся на середину минуты расписания.
        # Дубли исключены: уже виденные посты отсекает seen_posts.
        _last_tick_utc = now - timedelta(minutes=2)

    gap = int((now - _last_tick_utc).total_seconds() // 60)
    if gap <= 0:
        return  # эта минута уже обработана
    gap = min(gap, settings.TICK_CATCHUP_MINUTES)
    minutes = [now - timedelta(minutes=k) for k in range(gap - 1, -1, -1)]
    _last_tick_utc = now

    user_ids: list[int] = []
    for m in minutes:
        local = m.astimezone(_TZ)
        for uid in await db.get_users_for_time(local.hour, local.minute):
            if uid not in user_ids:
                user_ids.append(uid)

    if not user_ids:
        return

    logger.info("Tick %s (%s): %d users, %d min window",
                minutes[-1].astimezone(_TZ).strftime("%H:%M"),
                settings.TIMEZONE, len(user_ids), len(minutes))
    _spawn(_deliver_batch(bot, db, user_ids))


async def run_digest(bot: Bot, db: Database):
    """Резервный запуск для пользователей без расписания."""
    users = await db.get_all_active_users()
    targets = []
    for user in users:
        uid = user["user_id"]
        if await db.get_user_schedules(uid):
            continue
        targets.append(uid)
    if targets:
        await _deliver_batch(bot, db, targets)


async def _deliver_batch(bot: Bot, db: Database, user_ids: list[int]):
    sem = asyncio.Semaphore(max(1, settings.DIGEST_CONCURRENCY))

    async def one(uid: int):
        async with sem:
            await _safe_digest(bot, db, uid)

    await asyncio.gather(*(one(uid) for uid in user_ids))


async def _safe_digest(bot: Bot, db: Database, user_id: int):
    try:
        result = await send_user_digest(bot, db, user_id)
        if result.status != "no_channels":
            logger.info("User %d: digest %s (items=%d)", user_id, result.status, result.items)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Digest error uid=%d", user_id)


# ── Дайджест одного пользователя ─────────────────────────────────

async def _compute_since_hours(db: Database, user_id: int) -> float:
    """Окно выборки: с момента последнего успешного дайджеста (с запасом), в разумных границах."""
    last = await db.get_last_digest_at(user_id)
    if last is None:
        return float(settings.FIRST_DIGEST_LOOKBACK_HOURS)
    elapsed = (datetime.now(timezone.utc) - last).total_seconds() / 3600
    hours = elapsed + 1.0  # запас; дубли всё равно отсекает seen_posts
    return max(settings.MIN_LOOKBACK_HOURS, min(hours, float(settings.MAX_LOOKBACK_HOURS)))


async def _filter_unseen(db: Database, user_id: int, posts: list[Post]) -> list[Post]:
    """Один запрос к БД на канал (раньше — на каждый пост)."""
    by_channel: dict[str, list[Post]] = {}
    for p in posts:
        by_channel.setdefault(p.channel, []).append(p)

    fresh: list[Post] = []
    for channel, plist in by_channel.items():
        new_ids = set(await db.filter_new_posts(user_id, channel, [p.id for p in plist]))
        fresh.extend(p for p in plist if p.id in new_ids)
    fresh.sort(key=lambda p: p.date, reverse=True)
    return fresh


async def send_user_digest(
    bot: Bot,
    db: Database,
    user_id: int,
    channels: Optional[list[str]] = None,
    since_hours: Optional[float] = None,
    notify_empty: bool = False,
) -> DigestResult:
    """
    Собирает и отправляет дайджест пользователю.
    notify_empty=True (ручной /digest) — написать пользователю, если слать нечего.
    """
    lock = _user_locks.setdefault(user_id, asyncio.Lock())
    if lock.locked():
        return DigestResult("busy")
    async with lock:
        return await _build_and_send(bot, db, user_id, channels, since_hours, notify_empty)


async def _build_and_send(
    bot: Bot,
    db: Database,
    user_id: int,
    channels: Optional[list[str]],
    since_hours: Optional[float],
    notify_empty: bool,
) -> DigestResult:
    if channels is None:
        channels = await db.get_user_channels(user_id)
    if not channels:
        return DigestResult("no_channels")

    if since_hours is None:
        since_hours = await _compute_since_hours(db, user_id)

    # 1. Забираем и фильтруем посты
    posts = await fetch_all_user_channels(
        channels,
        limit_per_channel=settings.POSTS_PER_CHANNEL,
        since_hours=since_hours,
    )
    new_posts = await _filter_unseen(db, user_id, posts)

    # 2. Суммаризация
    result = SummaryResult()
    if new_posts:
        result = await summarize_posts(new_posts)

    # 3. Нечего отправлять
    if not result.items and not result.error:
        if result.consumed:
            # LLM посмотрела посты и ничего важного не нашла — не гоняем их повторно
            await db.mark_seen_many(user_id, [(p.channel, p.id) for p in result.consumed])
        logger.info("User %d: nothing to send (window %.1fh, %d new posts).",
                    user_id, since_hours, len(new_posts))
        if notify_empty:
            text = (
                "📭 Новых постов с прошлого дайджеста нет."
                if not new_posts else
                "📭 Новые посты есть, но ничего важного в них не нашлось."
            )
            try:
                await _send_chunk(bot, user_id, text)
            except TelegramForbiddenError:
                await db.deactivate_user(user_id)
                return DigestResult("blocked")
        return DigestResult("empty")

    # 4. Отправка
    msg = format_digest_message(
        items=result.items,
        api_error=result.error,
        lang=settings.DIGEST_LANGUAGE,
    )
    try:
        delivered = await _deliver(bot, user_id, msg)
    except TelegramForbiddenError:
        logger.warning("User %d blocked the bot — deactivating", user_id)
        await db.deactivate_user(user_id)
        return DigestResult("blocked")

    if delivered == 0:
        logger.error("User %d: digest NOT delivered, posts stay unseen", user_id)
        return DigestResult("failed")

    # 5. Фиксируем только после доставки и только при успешной обработке LLM
    if result.error:
        logger.warning("User %d: posts NOT marked seen due to AI error", user_id)
        return DigestResult("error")

    await db.mark_seen_many(user_id, [(p.channel, p.id) for p in result.consumed])
    await db.log_digest(user_id, len(result.items))
    logger.info("User %d: sent %d items (consumed %d posts).",
                user_id, len(result.items), len(result.consumed))
    return DigestResult("sent", items=len(result.items))


# ── Отправка сообщений ───────────────────────────────────────────

def _to_plain(text: str) -> str:
    """HTML → обычный текст (запасной вариант, если Telegram не принял разметку)."""
    text = re.sub(r'<a href="([^"]*)">(.*?)</a>', r"\2: \1", text)
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text))


async def _send_chunk(bot: Bot, chat_id: int, text: str) -> bool:
    """
    True — доставлено. TelegramForbiddenError пробрасывается наверх.
    Flood-control и сетевые сбои — повтор; ошибка разметки — повтор обычным текстом.
    """
    html_mode = True
    for _ in range(3):
        try:
            if html_mode:
                await bot.send_message(
                    chat_id, text, parse_mode="HTML", link_preview_options=_NO_PREVIEW
                )
            else:
                await bot.send_message(
                    chat_id, _to_plain(text), parse_mode=None, link_preview_options=_NO_PREVIEW
                )
            return True
        except TelegramRetryAfter as e:
            logger.warning("Flood control for %d: sleeping %ss", chat_id, e.retry_after)
            await asyncio.sleep(e.retry_after + 1)
        except TelegramNetworkError as e:
            logger.warning("Network error sending to %d: %s", chat_id, e)
            await asyncio.sleep(2)
        except TelegramBadRequest as e:
            if html_mode:
                logger.warning("HTML rejected for %d (%s) → plain text", chat_id, e)
                html_mode = False
            else:
                logger.error("Failed to send to %d even as plain text: %s", chat_id, e)
                return False
    return False


async def _deliver(bot: Bot, chat_id: int, text: str) -> int:
    """Отправляет текст частями, возвращает число доставленных частей."""
    delivered = 0
    for chunk in _split_message(text):
        if await _send_chunk(bot, chat_id, chunk):
            delivered += 1
        await asyncio.sleep(0.3)
    return delivered


# ── Разбиение длинных сообщений ──────────────────────────────────

def _fit_block(block: str, limit: int) -> list[str]:
    """Блок (новость) длиннее лимита режем по строкам; сверхдлинную строку усекаем."""
    if len(block) <= limit:
        return [block]
    pieces, buf = [], ""
    for line in block.split("\n"):
        if len(line) > limit:
            # сюда попадаем только при аномально длинной строке: убираем теги, чтобы не
            # оставить незакрытый тег, и не режем HTML-сущность пополам
            line = re.sub(r"<[^>]+>", "", line)[: limit - 1]
            line = re.sub(r"&[a-z#0-9]{0,6}$", "", line) + "…"
        candidate = f"{buf}\n{line}" if buf else line
        if len(candidate) <= limit:
            buf = candidate
        else:
            pieces.append(buf)
            buf = line
    if buf:
        pieces.append(buf)
    return pieces


def _split_message(text: str, limit: int = 4000) -> list[str]:
    """
    Разбить длинное сообщение на части. Режем по границам новостей
    (пустая строка), а не посреди новости; HTML-теги каждой строки остаются целыми.
    """
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    buf = ""
    for block in text.split("\n\n"):
        for piece in _fit_block(block, limit):
            candidate = f"{buf}\n\n{piece}" if buf else piece
            if len(candidate) <= limit:
                buf = candidate
            else:
                parts.append(buf)
                buf = piece
    if buf:
        parts.append(buf)
    return parts or [text[:limit]]
