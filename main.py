"""
main.py — запуск бота + планировщик.
С логированием в файл (для Railway).

Изменения:
  - У задач планировщика заданы max_instances / coalesce / misfire_grace_time.
  - Ежедневная очистка старых записей seen_posts.
  - При остановке отменяются фоновые рассылки.
"""
import asyncio
import logging
import logging.handlers
import os

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import settings
from database import Database
from handlers import router
from scheduler import cancel_background_tasks, run_digest, tick

# ── Логирование ──────────────────────────────────────────────────
LOG_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)
logger = logging.getLogger(__name__)

# httpx на INFO пишет строку на каждый запрос к t.me и LLM — слишком шумно
logging.getLogger("httpx").setLevel(logging.WARNING)

# Дополнительно пишем в файл (Railway сохраняет logs/)
if os.path.isdir("/app/logs"):
    file_handler = logging.handlers.RotatingFileHandler(
        "/app/logs/bot.log", maxBytes=5 * 1024 * 1024, backupCount=3
    )
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(file_handler)


async def cleanup(db: Database):
    """Чистим seen_posts старше SEEN_RETENTION_DAYS, чтобы таблица не росла бесконечно."""
    try:
        removed = await db.cleanup_seen(settings.SEEN_RETENTION_DAYS)
        logger.info("Cleanup: removed %d old seen_posts rows", removed)
    except Exception:
        logger.exception("Cleanup failed")


async def main():
    bot = Bot(token=settings.BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    db = Database()
    await db.init()
    await cleanup(db)

    scheduler = AsyncIOScheduler(timezone="UTC")

    # Каждую минуту — проверяем расписание пользователей.
    # tick() быстрый: тяжёлая работа уходит в фоновые задачи.
    scheduler.add_job(
        tick, "cron", minute="*", args=[bot, db], id="tick",
        max_instances=1, coalesce=True, misfire_grace_time=50,
    )

    # Резервный интервальный дайджест (для пользователей без расписания)
    scheduler.add_job(
        run_digest, "interval", hours=settings.DEFAULT_DIGEST_INTERVAL_HOURS,
        args=[bot, db], id="interval_digest",
        max_instances=1, coalesce=True, misfire_grace_time=300,
    )

    # Ежедневная очистка БД
    scheduler.add_job(
        cleanup, "cron", hour=3, minute=17, args=[db], id="cleanup",
        max_instances=1, coalesce=True,
    )

    scheduler.start()

    logger.info(
        "Bot started. Provider: %s, Model: %s, Fallback: %s, TZ: %s",
        settings.LLM_PROVIDER,
        settings.LLM_MODEL,
        settings.LLM_FALLBACK_MODEL,
        settings.TIMEZONE,
    )

    try:
        await dp.start_polling(bot, db=db, scheduler=scheduler)
    finally:
        scheduler.shutdown(wait=False)
        await cancel_background_tasks()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
