"""
handlers.py — все команды бота.

Изменения:
  - Команды и кнопки меню больше не «съедаются» состояниями FSM: middleware
    сбрасывает состояние, а хендлеры состояний принимают только обычный текст.
    Нетекстовые сообщения (стикер, фото) в состоянии ожидания обрабатываются отдельно.
  - При неверном вводе бот остаётся в состоянии (можно повторить или /cancel).
  - /digest: проверка каналов и всегда есть ответ («новых постов нет», «уже собирается»).
  - Роутер работает только в приватных чатах (раньше команды срабатывали и в группах).
  - Приветствие больше не упоминает Gemini и удалённый «Итог дня».
"""
import logging
import re
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove

from config import settings
from scheduler import send_user_digest

router = Router()
logger = logging.getLogger(__name__)

# Хендлеры этого роутера работают только в личке с ботом
router.message.filter(F.chat.type == "private")

# Человекочитаемое название часового пояса для сообщений
_TZ_LABEL = "МСК" if settings.TIMEZONE == "Europe/Moscow" else settings.TIMEZONE

# Тексты кнопок — в одном месте, чтобы клавиатура и фильтры не расходились
BTN_CHANNELS = "📋 Каналы"
BTN_ADD = "➕ Добавить канал"
BTN_SCHEDULE = "⏰ Расписание"
BTN_DIGEST = "📰 Дайджест сейчас"
BTN_HELP = "ℹ️ Помощь"
_MENU_BUTTONS = {BTN_CHANNELS, BTN_ADD, BTN_SCHEDULE, BTN_DIGEST, BTN_HELP}


# ── Утилиты ──────────────────────────────────────────────────────
def he(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def parse_channel_input(raw: str) -> str | None:
    raw = raw.strip()
    m = re.match(r"(?:https?://)?t(?:elegram)?\.me/(?:s/)?([A-Za-z0-9_]{3,})", raw, re.I)
    if m:
        return m.group(1).lower()
    if "joinchat" in raw or "+" in raw:
        return None
    username = raw.lstrip("@").strip().lower()
    return username if re.match(r"^[A-Za-z0-9_]{3,}$", username) else None


def parse_time(s: str) -> tuple[int, int] | None:
    """Парсит '09:00' или '9' → (9, 0). Время трактуется в settings.TIMEZONE."""
    s = s.strip()
    if ":" in s:
        parts = s.split(":")
        try:
            h, m = int(parts[0]), int(parts[1])
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h, m
        except ValueError:
            pass
    elif s.isdigit():
        h = int(s)
        if 0 <= h <= 23:
            return h, 0
    return None


# ── FSM ──────────────────────────────────────────────────────────
class AddChannel(StatesGroup):
    waiting = State()


class AddSchedule(StatesGroup):
    waiting = State()


class ResetStateMiddleware(BaseMiddleware):
    """
    Любая команда или кнопка меню отменяет текущий диалог (ожидание канала/времени).
    Это outer-middleware: срабатывает ДО подбора хендлера, поэтому хендлеры состояний
    не перехватывают команды. raw_state обновляем вручную — по нему работает StateFilter.
    """

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        state: FSMContext | None = data.get("state")
        text = event.text or ""
        if state is not None and data.get("raw_state") and (
            text.startswith("/") or text in _MENU_BUTTONS
        ):
            await state.clear()
            data["raw_state"] = None
        return await handler(event, data)


router.message.outer_middleware(ResetStateMiddleware())


# ── Клавиатура ───────────────────────────────────────────────────
def main_kb():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text=BTN_CHANNELS), KeyboardButton(text=BTN_ADD)],
        [KeyboardButton(text=BTN_SCHEDULE), KeyboardButton(text=BTN_DIGEST)],
        [KeyboardButton(text=BTN_HELP)],
    ], resize_keyboard=True)


# ── /start ────────────────────────────────────────────────────────
@router.message(CommandStart())
async def cmd_start(message: Message, db):
    await db.upsert_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "👋 Привет! Я бот-дайджест: читаю твои Telegram-каналы "
        "и собираю главное с помощью ИИ.\n\n"
        "<b>Что умею:</b>\n"
        "📱 Читать твои публичные Telegram-каналы\n"
        "📊 Объединять повторы и выбирать важное\n"
        f"⏰ Присылать дайджест в нужное время ({_TZ_LABEL})\n\n"
        "Начни с /add чтобы добавить каналы,\n"
        "затем /schedule чтобы задать время дайджеста.",
        parse_mode="HTML", reply_markup=main_kb(),
    )


# ── /help ─────────────────────────────────────────────────────────
@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Команды:</b>\n\n"
        "<b>Каналы:</b>\n"
        "/add <code>@channel</code> — добавить канал\n"
        "/remove <code>@channel</code> — удалить канал\n"
        "/channels — список каналов\n\n"
        "<b>Расписание:</b>\n"
        "/schedule <code>09:00</code> — добавить время дайджеста\n"
        "/unschedule <code>09:00</code> — удалить время\n"
        "/schedules — показать расписание\n\n"
        "<b>Дайджест:</b>\n"
        "/digest — получить дайджест прямо сейчас\n"
        "/resetseen — сбросить историю просмотренных постов\n"
        "/cancel — отменить текущее действие\n\n"
        f"⏰ Время указывается в <b>{_TZ_LABEL}</b>. "
        "Примеры: <code>09:00</code>, <code>21:30</code>",
        parse_mode="HTML",
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_kb())


# ── Каналы ────────────────────────────────────────────────────────
@router.message(Command("channels"))
@router.message(F.text == BTN_CHANNELS)
async def cmd_channels(message: Message, db):
    channels = await db.get_user_channels(message.from_user.id)
    if not channels:
        await message.answer("Каналов нет. Добавь через /add", reply_markup=main_kb())
        return
    lines = "\n".join(f"• @{he(ch)}" for ch in channels)
    await message.answer(f"📋 <b>Твои каналы:</b>\n\n{lines}",
                         parse_mode="HTML", reply_markup=main_kb())


@router.message(Command("add"))
@router.message(F.text == BTN_ADD)
async def cmd_add_start(message: Message, state: FSMContext, db):
    text = message.text or ""
    parts = text.split(maxsplit=1)
    cmd = parts[0].split("@")[0] if parts else ""

    if cmd == "/add" and len(parts) == 2:
        await _do_add(message, parts[1], db)
        return

    await state.set_state(AddChannel.waiting)
    await message.answer(
        "Отправь username или ссылку:\n"
        "<code>@rbc_news</code>  или  <code>https://t.me/rbc_news</code>\n\n"
        "Отмена — /cancel",
        parse_mode="HTML", reply_markup=ReplyKeyboardRemove(),
    )


@router.message(AddChannel.waiting, F.text, ~F.text.startswith("/"))
async def cmd_add_input(message: Message, state: FSMContext, db):
    if not parse_channel_input(message.text):
        # остаёмся в состоянии — можно поправить ввод
        await message.answer(
            "❌ Не распознан канал. Пришли <code>@username</code> или "
            "<code>https://t.me/username</code> (или /cancel).\n"
            "Приватные каналы по инвайт-ссылкам не поддерживаются.",
            parse_mode="HTML")
        return
    await state.clear()
    await _do_add(message, message.text, db)


@router.message(AddChannel.waiting)
async def cmd_add_non_text(message: Message):
    await message.answer("Пришли username или ссылку на канал текстом (или /cancel).")


async def _do_add(message: Message, raw: str, db):
    username = parse_channel_input(raw)
    if not username:
        await message.answer(
            "❌ Не распознан канал.\n"
            "Формат: <code>@username</code> или <code>https://t.me/username</code>\n"
            "Приватные каналы по инвайт-ссылкам не поддерживаются.",
            parse_mode="HTML", reply_markup=main_kb())
        return
    added = await db.add_channel(message.from_user.id, username)
    if added:
        await message.answer(f"✅ <code>@{he(username)}</code> добавлен!",
                             parse_mode="HTML", reply_markup=main_kb())
    else:
        await message.answer(f"⚠️ <code>@{he(username)}</code> уже в списке.",
                             parse_mode="HTML", reply_markup=main_kb())


@router.message(Command("remove"))
async def cmd_remove(message: Message, db):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        username = parse_channel_input(parts[1])
        if username:
            removed = await db.remove_channel(message.from_user.id, username)
            if removed:
                await message.answer(f"✅ <code>@{he(username)}</code> удалён.",
                                     parse_mode="HTML", reply_markup=main_kb())
            else:
                await message.answer(f"❌ <code>@{he(username)}</code> не найден.",
                                     parse_mode="HTML", reply_markup=main_kb())
            return
    channels = await db.get_user_channels(message.from_user.id)
    lines = "\n".join(f"• @{he(ch)}" for ch in channels) if channels else "—"
    await message.answer(
        f"Напиши: <code>/remove @username</code>\n\nТвои каналы:\n{lines}",
        parse_mode="HTML", reply_markup=main_kb())


# ── Расписание ────────────────────────────────────────────────────
@router.message(Command("schedules"))
@router.message(F.text == BTN_SCHEDULE)
async def cmd_schedules(message: Message, db):
    schedules = await db.get_user_schedules(message.from_user.id)
    if not schedules:
        await message.answer(
            "Расписание не задано.\n\n"
            "Добавь: <code>/schedule 09:00</code>\n"
            "Можно несколько: <code>/schedule 21:00</code>\n\n"
            f"⏰ Время в <b>{_TZ_LABEL}</b>",
            parse_mode="HTML", reply_markup=main_kb())
        return
    lines = "\n".join(
        f"• {s['hour']:02d}:{s['minute']:02d} {_TZ_LABEL}" for s in schedules
    )
    await message.answer(
        f"⏰ <b>Расписание дайджестов:</b>\n\n{lines}\n\n"
        f"Удалить: <code>/unschedule 09:00</code>",
        parse_mode="HTML", reply_markup=main_kb())


@router.message(Command("schedule"))
async def cmd_schedule_add(message: Message, state: FSMContext, db):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        t = parse_time(parts[1])
        if t:
            await _do_add_schedule(message, t, db)
            return
    await state.set_state(AddSchedule.waiting)
    await message.answer(
        f"Укажи время в формате <code>ЧЧ:ММ</code> ({_TZ_LABEL}):\n"
        f"Например: <code>09:00</code> или <code>21:30</code>\n\n"
        f"Отмена — /cancel",
        parse_mode="HTML", reply_markup=ReplyKeyboardRemove())


@router.message(AddSchedule.waiting, F.text, ~F.text.startswith("/"))
async def cmd_schedule_input(message: Message, state: FSMContext, db):
    t = parse_time(message.text)
    if not t:
        # остаёмся в состоянии — можно поправить ввод
        await message.answer(
            f"❌ Неверный формат. Пример: <code>09:00</code> ({_TZ_LABEL}) или /cancel",
            parse_mode="HTML")
        return
    await state.clear()
    await _do_add_schedule(message, t, db)


@router.message(AddSchedule.waiting)
async def cmd_schedule_non_text(message: Message):
    await message.answer("Пришли время текстом, например <code>09:00</code> (или /cancel).",
                         parse_mode="HTML")


async def _do_add_schedule(message: Message, t: tuple[int, int], db):
    added = await db.add_schedule(message.from_user.id, t[0], t[1])
    if added:
        await message.answer(
            f"✅ Дайджест будет приходить в "
            f"<b>{t[0]:02d}:{t[1]:02d} {_TZ_LABEL}</b>",
            parse_mode="HTML", reply_markup=main_kb())
    else:
        await message.answer(
            f"⚠️ Время {t[0]:02d}:{t[1]:02d} {_TZ_LABEL} уже задано.",
            reply_markup=main_kb())


@router.message(Command("unschedule"))
async def cmd_unschedule(message: Message, db):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        t = parse_time(parts[1])
        if t:
            removed = await db.remove_schedule(message.from_user.id, t[0], t[1])
            if removed:
                await message.answer(
                    f"✅ Время {t[0]:02d}:{t[1]:02d} {_TZ_LABEL} удалено из расписания.",
                    reply_markup=main_kb())
            else:
                await message.answer(
                    f"❌ Время {t[0]:02d}:{t[1]:02d} {_TZ_LABEL} не найдено.",
                    reply_markup=main_kb())
            return
    await message.answer(
        f"Формат: <code>/unschedule 09:00</code> ({_TZ_LABEL})",
        parse_mode="HTML", reply_markup=main_kb())


# ── Дайджест сейчас ───────────────────────────────────────────────
@router.message(Command("digest"))
@router.message(F.text == BTN_DIGEST)
async def cmd_digest_now(message: Message, db):
    user_id = message.from_user.id
    channels = await db.get_user_channels(user_id)
    if not channels:
        await message.answer("Каналов нет. Добавь через /add", reply_markup=main_kb())
        return

    await message.answer("⏳ Собираю новости (10–30 сек)...")
    try:
        result = await send_user_digest(
            bot=message.bot, db=db, user_id=user_id,
            channels=channels, notify_empty=True,
        )
    except Exception as e:
        logger.error("Manual digest: %s", e, exc_info=True)
        await message.answer(
            f"❌ Ошибка:\n<code>{he(str(e))}</code>",
            parse_mode="HTML", reply_markup=main_kb())
        return

    if result.status == "busy":
        await message.answer("⏳ Дайджест уже собирается — подожди немного.",
                             reply_markup=main_kb())
    elif result.status == "failed":
        await message.answer("❌ Не удалось отправить дайджест. Попробуй позже.",
                             reply_markup=main_kb())


# ── Сброс истории просмотренных ──────────────────────────────────
@router.message(Command("resetseen"))
async def cmd_reset_seen(message: Message, db):
    count = await db.reset_seen(message.from_user.id)
    await message.answer(
        f"♻️ История сброшена (записей: <b>{count}</b>). "
        f"Следующий /digest покажет посты за последние "
        f"{settings.FIRST_DIGEST_LOOKBACK_HOURS} ч заново.",
        parse_mode="HTML", reply_markup=main_kb())
