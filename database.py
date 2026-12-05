"""
database.py — SQLite: пользователи, каналы, расписания, история дайджестов.

Изменения:
  - seen_posts получил колонку seen_at (+ автомиграция) и очистку старых записей.
  - get_last_digest_at: «водяной знак» для окна выборки постов.
  - mark_seen_many: один коннект/коммит на все посты вместо N.
  - deactivate_user: бот заблокирован → пользователь больше не обрабатывается.
  - upsert_user возвращает active=1 (после /start).
  - reset_seen сбрасывает и водяной знак (иначе окно осталось бы узким).
"""
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import aiosqlite

from config import settings

logger = logging.getLogger(__name__)

_SCHEMA = """
    PRAGMA journal_mode=WAL;

    CREATE TABLE IF NOT EXISTS users (
        user_id     INTEGER PRIMARY KEY,
        username    TEXT,
        created_at  TEXT DEFAULT (datetime('now')),
        active      INTEGER DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS channels (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        username    TEXT NOT NULL,
        title       TEXT,
        added_at    TEXT DEFAULT (datetime('now')),
        UNIQUE(user_id, username)
    );

    CREATE TABLE IF NOT EXISTS schedules (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        hour        INTEGER NOT NULL,
        minute      INTEGER NOT NULL DEFAULT 0,
        UNIQUE(user_id, hour, minute)
    );

    CREATE TABLE IF NOT EXISTS digest_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        sent_at     TEXT DEFAULT (datetime('now')),
        news_count  INTEGER,
        summary     TEXT
    );

    CREATE TABLE IF NOT EXISTS seen_posts (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        channel     TEXT NOT NULL,
        post_id     INTEGER NOT NULL,
        seen_at     TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(user_id, channel, post_id)
    );

    -- Индексы. UNIQUE(user_id, channel, post_id) уже покрывает выборки по seen_posts,
    -- поэтому старый idx_seen_user_channel был лишним.
    DROP INDEX IF EXISTS idx_seen_user_channel;
    DROP INDEX IF EXISTS idx_schedules_user_time;
    DROP INDEX IF EXISTS idx_digest_log_user;

    -- tick() каждую минуту ищет по (hour, minute)
    CREATE INDEX IF NOT EXISTS idx_schedules_time
        ON schedules(hour, minute);
    CREATE INDEX IF NOT EXISTS idx_digest_log_user_sent
        ON digest_log(user_id, sent_at);
"""


class Database:
    def __init__(self, path: str = None):
        self.path = path or settings.DB_PATH

    async def init(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)

        async with aiosqlite.connect(self.path) as db:
            await db.executescript(_SCHEMA)
            await self._migrate(db)
            await db.commit()
        logger.info("Database initialized: %s", self.path)

    @staticmethod
    async def _migrate(db: aiosqlite.Connection):
        """Добавляет seen_at в БД, созданную старой версией бота."""
        cur = await db.execute("PRAGMA table_info(seen_posts)")
        cols = {r[1] for r in await cur.fetchall()}
        if "seen_at" not in cols:
            # SQLite не позволяет ADD COLUMN с неконстантным DEFAULT → без дефолта
            await db.execute("ALTER TABLE seen_posts ADD COLUMN seen_at TEXT")
            await db.execute(
                "UPDATE seen_posts SET seen_at = datetime('now') WHERE seen_at IS NULL"
            )
            logger.info("Migrated seen_posts: added seen_at")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_seen_seen_at ON seen_posts(seen_at)"
        )

    # ── Пользователи ──────────────────────────────────────────────
    async def upsert_user(self, user_id: int, username: Optional[str] = None):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO users(user_id, username) VALUES(?,?)
                   ON CONFLICT(user_id) DO UPDATE
                   SET username=excluded.username, active=1""",
                (user_id, username),
            )
            await db.commit()

    async def deactivate_user(self, user_id: int):
        """Пользователь заблокировал бота — перестаём слать ему дайджесты."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
            await db.commit()

    async def get_all_active_users(self) -> list[dict]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM users WHERE active=1")
            return [dict(r) for r in await cur.fetchall()]

    async def get_user(self, user_id: int) -> Optional[dict]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    # ── Каналы ────────────────────────────────────────────────────
    async def add_channel(self, user_id: int, username: str, title: str = "") -> bool:
        try:
            async with aiosqlite.connect(self.path) as db:
                await db.execute(
                    "INSERT INTO channels(user_id, username, title) VALUES(?,?,?)",
                    (user_id, username.lower().lstrip("@"), title),
                )
                await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def remove_channel(self, user_id: int, username: str) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "DELETE FROM channels WHERE user_id=? AND username=?",
                (user_id, username.lower().lstrip("@")),
            )
            await db.commit()
            return cur.rowcount > 0

    async def get_user_channels(self, user_id: int) -> list[str]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT username FROM channels WHERE user_id=? ORDER BY id", (user_id,)
            )
            return [r[0] for r in await cur.fetchall()]

    # ── Расписание ────────────────────────────────────────────────
    async def add_schedule(self, user_id: int, hour: int, minute: int = 0) -> bool:
        try:
            async with aiosqlite.connect(self.path) as db:
                await db.execute(
                    "INSERT INTO schedules(user_id, hour, minute) VALUES(?,?,?)",
                    (user_id, hour, minute),
                )
                await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def remove_schedule(self, user_id: int, hour: int, minute: int = 0) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "DELETE FROM schedules WHERE user_id=? AND hour=? AND minute=?",
                (user_id, hour, minute),
            )
            await db.commit()
            return cur.rowcount > 0

    async def get_user_schedules(self, user_id: int) -> list[dict]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT hour, minute FROM schedules WHERE user_id=? ORDER BY hour, minute",
                (user_id,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_users_for_time(self, hour: int, minute: int) -> list[int]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """SELECT DISTINCT s.user_id FROM schedules s
                   JOIN users u ON u.user_id = s.user_id
                   WHERE s.hour=? AND s.minute=? AND u.active=1""",
                (hour, minute),
            )
            return [r[0] for r in await cur.fetchall()]

    # ── Seen posts ────────────────────────────────────────────────
    async def mark_seen_many(self, user_id: int, items: list[tuple[str, int]]):
        """items: [(channel, post_id), ...] — один коннект и один коммит."""
        if not items:
            return
        async with aiosqlite.connect(self.path) as db:
            await db.executemany(
                """INSERT OR IGNORE INTO seen_posts(user_id, channel, post_id, seen_at)
                   VALUES(?,?,?,datetime('now'))""",
                [(user_id, ch, pid) for ch, pid in items],
            )
            await db.commit()

    async def filter_new_posts(self, user_id: int, channel: str, post_ids: list[int]) -> list[int]:
        """Возвращает те post_ids канала, которых пользователь ещё не видел."""
        if not post_ids:
            return []
        ph = ",".join("?" * len(post_ids))
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                f"SELECT post_id FROM seen_posts WHERE user_id=? AND channel=? AND post_id IN ({ph})",
                [user_id, channel, *post_ids],
            )
            seen = {r[0] for r in await cur.fetchall()}
        return [pid for pid in post_ids if pid not in seen]

    async def reset_seen(self, user_id: int) -> int:
        """
        Сбросить историю просмотренных постов пользователя.
        Заодно чистим digest_log: от него считается окно выборки, и без этого
        следующий дайджест после сброса показал бы только последний час.
        """
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("DELETE FROM seen_posts WHERE user_id=?", (user_id,))
            count = cur.rowcount
            await db.execute("DELETE FROM digest_log WHERE user_id=?", (user_id,))
            await db.commit()
            return count

    async def cleanup_seen(self, days: int) -> int:
        """Удалить записи seen_posts старше N дней. Возвращает число удалённых."""
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "DELETE FROM seen_posts WHERE seen_at < datetime('now', ?)",
                (f"-{int(days)} days",),
            )
            await db.commit()
            return cur.rowcount

    # ── Лог дайджестов ───────────────────────────────────────────
    async def log_digest(self, user_id: int, news_count: int, summary: str = ""):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO digest_log(user_id,news_count,summary) VALUES(?,?,?)",
                (user_id, news_count, summary),
            )
            await db.commit()

    async def get_last_digest_at(self, user_id: int) -> Optional[datetime]:
        """Время последнего УСПЕШНО доставленного дайджеста (UTC) или None."""
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT MAX(sent_at) FROM digest_log WHERE user_id=?", (user_id,)
            )
            row = await cur.fetchone()
        if not row or not row[0]:
            return None
        try:
            return datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
