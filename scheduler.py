"""
scheduler.py — тик каждую минуту.

Изменения:
  - «Итог дня» УДАЛЁН: generate_day_summary больше не вызывается.
  - В format_digest_message больше не передаётся day_summary.
  - В log_digest больше не пишется summary.
  - Веб-новости по-прежнему отключены.
  - send_user_digest теперь ПУБЛИЧНАЯ функция (было _send_user_digest)
    и возвращает True, если дайджест был отправлен, False — если отправлять
    было нечего (используется в /digest для ответа пользователю).
"""
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError

from channel_reader import fetch_all_user_channels
from config import settings
from database import Database
from summarizer import (
    summarize_posts,
    format_digest_message,
)

logger = logging.getLogger(__name__)

_TZ = ZoneInfo(settings.TIMEZONE)


async def tick(bot: Bot, db: Database):
    """Каждую минуту: проверяем у кого сейчас время дайджеста."""
    now = datetime.now(_TZ)
    user_ids = await db.get_users_for_time(now.hour, now.minute)
    if not user_ids:
        return
    logger.info("Tick %02d:%02d (%s) — %d users",
                now.hour, now.minute, settings.TIMEZONE, len(user_ids))

    for i, uid in enumerate(user_ids):
        channels = await db.get_user_channels(uid)
        try:
            await send_user_digest(bot, db, None, uid, channels,
                                   settings.DEFAULT_DIGEST_INTERVAL_HOURS)
        except TelegramForbiddenError:
            logger.warning("User %d blocked bot", uid)
        except Exception as e:
            logger.error("Digest error uid=%d: %s", uid, e)

        if i < len(user_ids) - 1:
            await asyncio.sleep(1.5)


async def run_digest(bot: Bot, db: Database):
    """Резервный запуск для пользователей без расписания."""
    users = await db.get_all_active_users()
    for i, user in enumerate(users):
        uid = user["user_id"]
        if await db.get_user_schedules(uid):
            continue
        channels = await db.get_user_channels(uid)
        if not channels:
            continue
        try:
            await send_user_digest(bot, db, None, uid, channels,
                                   settings.DEFAULT_DIGEST_INTERVAL_HOURS)
        except Exception as e:
            logger.error("Interval digest uid=%d: %s", uid, e)

        if i < len(users) - 1:
            await asyncio.sleep(1.5)


async def send_user_digest(bot, db, client, user_id, channels, since_hours) -> bool:
    """
    Собрать и отправить дайджест пользователю.

    Возвращает True, если сообщение отправлено (включая случай с ошибкой LLM,
    когда текст с пояснением всё же доходит до пользователя),
    False — если отправлять было нечего.
    """
    # 1. Telegram-каналы
    tg_items, tg_error = [], None
    if channels:
        posts = await fetch_all_user_channels(
            channels,
            limit_per_channel=settings.POSTS_PER_CHANNEL,
            since_hours=since_hours,
        )
        new_posts = []
        for post in posts:
            if await db.filter_new_posts(user_id, post.channel, [post.id]):
                new_posts.append(post)

        if new_posts:
            tg_items, tg_error = await summarize_posts(new_posts)
            if tg_items and not tg_error:
                for post in new_posts:
                    await db.mark_seen(user_id, post.channel, [post.id])
            elif tg_error:
                logger.warning(
                    "User %d: posts NOT marked seen due to AI error", user_id
                )

    # 2. Веб-новости ОТКЛЮЧЕНЫ.
    web_items = []
    all_items = tg_items
    api_error = tg_error

    if not all_items and not api_error:
        logger.info("User %d: nothing to send.", user_id)
        return False

    # 3. Отправка
    msg = format_digest_message(
        tg_items=tg_items,
        web_items=web_items,
        api_error=api_error,
        lang=settings.DIGEST_LANGUAGE,
    )

    chunks = _split_message(msg)
    for chunk in chunks:
        try:
            await bot.send_message(
                chat_id=user_id, text=chunk,
                parse_mode="HTML", disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error("Failed to send chunk to %d: %s", user_id, e)
        await asyncio.sleep(0.3)

    await db.log_digest(user_id, len(all_items))
    logger.info("User %d: sent %d items (tg=%d).",
                user_id, len(all_items), len(tg_items))
    return True


def _split_message(text: str, limit: int = 4000) -> list[str]:
    """Разбить длинное сообщение на части по границам абзацев."""
    if len(text) <= limit:
        return [text]
    parts, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > limit:
            if buf:
                parts.append(buf.rstrip())
            buf = line + "\n"
        else:
            buf += line + "\n"
    if buf.strip():
        parts.append(buf.rstrip())
    return parts or [text[:limit]]
