"""
summarizer.py — Мультипровайдерный клиент для LLM (Gemini, DeepSeek, Qwen, OpenRouter).

Все провайдеры вызываются через единый OpenAI-совместимый SDK.
Выбор провайдера и модели осуществляется через переменные окружения.

Изменения:
  - summarize_posts возвращает SummaryResult: items, error и consumed —
    список постов, которые реально были обработаны (их и нужно помечать seen).
    Посты, не влезшие в MAX_POSTS_TO_AI, остаются непрочитанными и уйдут в следующий дайджест.
  - Пустой, но валидный ответ LLM ({"items": []}) отличается от нечитаемого ответа.
  - URL из ответа LLM принимается только если он совпадает с реальным URL поста,
    и всегда экранируется перед вставкой в HTML.
  - При 400 сокращается список постов (а не обрезается строка промпта посреди поста).
  - Модели-рассуждатели (deepseek-reasoner, r1, qwq…): без temperature и response_format,
    с запасом токенов; <think>…</think> вырезается из ответа.
  - Ошибка при отсутствии новостей больше не маскируется под «всё тихо».
"""
import asyncio
import html as html_lib
import json
import logging
import random
import re
from dataclasses import dataclass, field
from typing import Optional

from openai import AsyncOpenAI

from config import settings

logger = logging.getLogger(__name__)


# ── Инициализация единого клиента ────────────────────────────────
_client = AsyncOpenAI(
    api_key=settings.get_api_key(),
    base_url=settings.get_base_url(),
    default_headers=(
        {"HTTP-Referer": "https://github.com/your-bot", "X-Title": "News Digest Bot"}
        if settings.provider_name() == "openrouter" else None
    ),
)


# ── Модели данных ────────────────────────────────────────────────

@dataclass
class DigestItem:
    title: str
    summary: str
    why: str = ""
    framing: str = ""
    importance: int = 5
    channel: str = ""
    url: str = ""


@dataclass
class SummaryResult:
    items: list[DigestItem] = field(default_factory=list)
    error: Optional[str] = None
    # Посты, которые можно пометить как просмотренные (только при успешном ответе LLM):
    # реально отправленные в промпт + мусорные, которые не имеет смысла показывать никогда.
    consumed: list = field(default_factory=list)


class LLMError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


# ── Обработка ошибок ─────────────────────────────────────────────

_ERROR_HINTS = {
    400: "❌ LLM отклонил запрос (400).",
    401: "❌ Неверный API ключ для выбранного провайдера.",
    402: "❌ Недостаточно средств на балансе провайдера.",
    429: "⚠️ Лимит запросов LLM. Попробуй позже.",
    503: "⚠️ LLM временно перегружен. Попробуй позже.",
}

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}

# Модели-рассуждатели: не принимают temperature/response_format,
# а токены «размышления» входят в max_tokens.
_REASONING_RE = re.compile(r"(reasoner|(^|[-/:])r1($|[-/:])|qwq|thinking)", re.I)
_REASONING_EXTRA_TOKENS = 8000


def _is_reasoning_model(model: str) -> bool:
    return bool(_REASONING_RE.search(model))


def _status_of(e: Exception) -> Optional[int]:
    status = getattr(e, "status_code", None)
    return status if isinstance(status, int) else None


# ── Робастная очистка текста ─────────────────────────────────────

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ZEROWIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_VARIATION_RE = re.compile(r"[\ufe00-\ufe0f]")
_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _clean_text(text: str) -> str:
    if not text:
        return ""
    text = _CONTROL_RE.sub("", text)
    text = _ZEROWIDTH_RE.sub("", text)
    text = _VARIATION_RE.sub("", text)
    text = _SURROGATE_RE.sub("", text)
    text = _EMOJI_RE.sub("", text)
    text = text.replace('"', "'").replace("\\", "").replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _is_clean_enough(text: str) -> bool:
    if not text or len(text) < 30:
        return False
    printable = sum(1 for c in text if c.isprintable() or c.isspace())
    return printable / len(text) > 0.8


def _s(value, limit: int) -> str:
    """Строковое поле из ответа LLM: одна строка, без лишних пробелов, с лимитом."""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _importance(value) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return 5
    return max(1, min(10, n))


# ── Устойчивый парсинг JSON ──────────────────────────────────────

_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_MISSING = object()


def _items_from_parsed(data) -> Optional[list[dict]]:
    """
    Достаёт список объектов из распарсенного JSON.
    [] — валидный пустой ответ; None — формат не распознан.
    """
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        v = data.get("items")
        if isinstance(v, list):
            return [d for d in v if isinstance(d, dict)]
        # LLM могла назвать ключ иначе: {"news": [...]}
        for v in data.values():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                return list(v)
        if "title" in data:  # единственный объект без обёртки
            return [data]
        if any(isinstance(v, list) and not v for v in data.values()):
            return []
    return None


def _repair_candidates(chunk: str):
    yield chunk
    no_trailing = re.sub(r",\s*([}\]])", r"\1", chunk)
    yield no_trailing
    yield re.sub(r"(?<!\\)'", '"', no_trailing)


def _try_load(chunk: str):
    for candidate in _repair_candidates(chunk):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


def _scan_objects(text: str) -> list[str]:
    """Сбалансированные {...} верхнего уровня; скобки внутри строк не считаются."""
    chunks: list[str] = []
    depth, start, in_str, esc = 0, None, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if depth > 0 and ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                chunks.append(text[start:i + 1])
                start = None
    return chunks


def _extract_json_array(raw: str) -> Optional[list[dict]]:
    """
    Возвращает список объектов, [] для валидного пустого ответа
    или None, если ответ разобрать не удалось.
    """
    if not raw:
        return None

    cleaned = _THINK_RE.sub("", raw).strip()
    fence = _FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        data = _MISSING
    if data is not _MISSING:
        found = _items_from_parsed(data)
        if found is not None:
            return found

    # Fallback (например, ответ обрезан по max_tokens): вытаскиваем целые объекты.
    # Начинаем с первого '[', чтобы не склеивать обёртку {"items": ...} в один объект.
    bracket = cleaned.find("[")
    tail = cleaned[bracket:] if bracket != -1 else cleaned
    items = []
    for chunk in _scan_objects(tail):
        obj = _try_load(chunk)
        if isinstance(obj, dict) and "title" in obj:
            items.append(obj)
    if items:
        logger.info("Recovered %d objects from partial JSON", len(items))
        return items
    return None


# ── Вызов LLM ───────────────────────────────────────────────────

async def _llm_call(
    model: str,
    system: str,
    user: str,
    max_tokens: int,
    json_mode: bool = True,
) -> str:
    """Один вызов LLM через OpenAI-совместимый SDK."""
    reasoning = _is_reasoning_model(model)
    kwargs = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens + (_REASONING_EXTRA_TOKENS if reasoning else 0),
    }
    if not reasoning:
        kwargs["temperature"] = 0.3
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

    response = await _client.chat.completions.create(**kwargs)
    return (response.choices[0].message.content or "").strip()


async def _llm(
    system: str,
    user: str,
    max_tokens: int = 2000,
    json_mode: bool = True,
) -> str:
    """Вызов LLM с retry + fallback. При неудаче бросает LLMError."""
    models = [settings.LLM_MODEL]
    if settings.LLM_FALLBACK_MODEL and settings.LLM_FALLBACK_MODEL != settings.LLM_MODEL:
        models.append(settings.LLM_FALLBACK_MODEL)

    max_retries = max(1, settings.LLM_MAX_RETRIES)
    last_error: Optional[Exception] = None

    for model_idx, model in enumerate(models):
        if model_idx > 0:
            logger.info("Falling back to model: %s", model)

        use_json = json_mode
        for attempt in range(1, max_retries + 1):
            try:
                result = await _llm_call(model, system, user, max_tokens, use_json)
                if model_idx > 0:
                    logger.info("Fallback model %s succeeded", model)
                return result

            except Exception as e:
                last_error = e
                status = _status_of(e)

                if status == 400:
                    if use_json:
                        use_json = False
                        logger.warning("400 error → retrying without JSON mode")
                        continue
                    logger.error("400 persists after disabling JSON mode")
                    break

                if status is not None and status not in _RETRYABLE_STATUS:
                    logger.error(
                        "Non-retryable error %s: %s",
                        status, _ERROR_HINTS.get(status, f"HTTP {status}"),
                    )
                    break

                if attempt < max_retries:
                    delay = settings.LLM_RETRY_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 1)
                    logger.warning(
                        "LLM %s error (attempt %d/%d), retrying in %.1fs: %s",
                        status, attempt, max_retries, delay, e,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error("Model %s failed after %d attempts: %s", model, max_retries, e)

    status = _status_of(last_error) if last_error else None
    message = _ERROR_HINTS.get(status) if status else None
    raise LLMError(
        message or f"⚠️ LLM error after all attempts: {str(last_error)[:300]}",
        status,
    ) from last_error


# ── Форматирование постов ────────────────────────────────────────

def _fmt_posts(posts) -> str:
    limit = settings.POST_TEXT_LIMIT
    lines = []
    for i, p in enumerate(posts, 1):
        date_str = p.date.strftime("%d.%m %H:%M")
        text = _clean_text(p.text[:limit])
        if not text:
            continue
        lines.append(f"[{i}] @{p.channel} | {date_str} | {text} | URL: {p.url}")
    return "\n".join(lines)


# ── Основной промпт ──────────────────────────────────────────────

_SYSTEM_PROMPT = (
    "You are an editor of a personal news digest from Telegram channels.\n"
    "Your task: select important posts from the PROVIDED LIST and compress them "
    "into short, informative summaries.\n\n"
    "1. SOURCE OF TRUTH — only the post texts in the list. Do NOT add facts.\n"
    "2. DEDUPLICATION. Merge same events. Note framing differences.\n"
    "3. FILTERING. Discard ads, memes, weather, sports without context.\n"
    "4. PRIORITIES: AI/Tech, Business, Economics, Politics, Regulations, Analysis.\n"
    "5. LANGUAGE: ALL text field VALUES must be in RUSSIAN.\n"
    "6. FORMAT: STRICTLY a JSON object with a single key 'items' containing an array of objects.\n"
    "7. URL: copy the URL of the most relevant post EXACTLY as given in the list, or leave empty.\n\n"
    "Schema:\n"
    "{\n"
    '  "items": [\n'
    "    {\n"
    '      "title": "up to 80 chars, RUSSIAN",\n'
    '      "summary": "1-2 sentences, RUSSIAN",\n'
    '      "why": "1 sentence, RUSSIAN",\n'
    '      "framing": "differences, RUSSIAN or empty",\n'
    '      "importance": 1-10,\n'
    '      "channel": "@channel1, @channel2",\n'
    '      "url": "link or empty"\n'
    "    }\n"
    "  ]\n"
    "}\n\n"
    "Return no more than the requested number of items. If all garbage, return {\"items\": []}."
)


def _build_user_prompt(posts) -> str:
    return (
        f"Analyze {len(posts)} posts. Select up to {settings.MAX_NEWS_IN_DIGEST} most important.\n"
        "REMINDER: all text values in Russian. Return a JSON object with key 'items'.\n\n"
        f"Posts:\n{_fmt_posts(posts)}\n\nJSON:"
    )


# ── URL: принимаем только реальные ссылки на посты ───────────────

_URL_RE = re.compile(r"https?://[^\s,;<>\"')\]]+")


def _norm_url(u: str) -> str:
    return u.strip().rstrip("/").lower()


def _pick_url(raw, known: dict[str, str]) -> str:
    """known: нормализованный URL → оригинальный URL поста."""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if _norm_url(raw) in known:
        return known[_norm_url(raw)]
    for candidate in _URL_RE.findall(raw):
        norm = _norm_url(candidate.rstrip(".,;)"))
        if norm in known:
            return known[norm]
    return ""  # выдуманная ссылка — лучше без ссылки, чем с неверной


# ── Основная функция ─────────────────────────────────────────────

async def summarize_posts(posts) -> SummaryResult:
    if not posts:
        return SummaryResult()

    # Мусор отбрасываем ДО обрезки по лимиту, чтобы он не занимал места в промпте
    clean, junk = [], []
    for p in posts:
        (clean if _is_clean_enough(_clean_text(p.text)) else junk).append(p)

    clean.sort(key=lambda p: p.date, reverse=True)
    batch = clean[: settings.MAX_POSTS_TO_AI]
    if len(clean) > len(batch):
        logger.info(
            "%d posts exceed MAX_POSTS_TO_AI=%d — оставлены на следующий дайджест",
            len(clean) - len(batch), settings.MAX_POSTS_TO_AI,
        )

    if not batch:
        return SummaryResult(consumed=junk)

    max_tokens = 700 + settings.MAX_NEWS_IN_DIGEST * 350

    try:
        while True:
            try:
                raw = await _llm(
                    _SYSTEM_PROMPT, _build_user_prompt(batch),
                    max_tokens=max_tokens, json_mode=True,
                )
                break
            except LLMError as e:
                # 400 — обычно слишком большой/неприемлемый промпт: режем список постов
                if e.status == 400 and len(batch) > 10:
                    batch = batch[: len(batch) // 2]
                    logger.warning("400 error → batch сокращён до %d постов", len(batch))
                    continue
                raise
    except LLMError as e:
        logger.error("summarize_posts: %s", e)
        return SummaryResult(error=str(e))
    except Exception as e:
        logger.error("summarize_posts unexpected: %s", e, exc_info=True)
        return SummaryResult(error=f"⚠️ Error: {e}")

    logger.debug("RAW LLM RESPONSE (first 300 chars): %r", raw[:300])

    data = _extract_json_array(raw)
    if data is None:
        logger.error("Unparseable LLM response: %r", raw[:300])
        return SummaryResult(
            error="⚠️ LLM вернул ответ в неожиданном формате. Попробуй позже."
        )

    known_urls = {_norm_url(p.url): p.url for p in batch}
    items: list[DigestItem] = []
    for d in data:
        title = _s(d.get("title"), 200)
        summary = _s(d.get("summary"), 1000)
        if not title or not summary:  # пустышки
            continue
        items.append(DigestItem(
            title=title,
            summary=summary,
            why=_s(d.get("why"), 500),
            framing=_s(d.get("framing"), 500),
            importance=_importance(d.get("importance", 5)),
            channel=_s(d.get("channel"), 200),
            url=_pick_url(d.get("url"), known_urls),
        ))

    items.sort(key=lambda x: x.importance, reverse=True)
    items = items[: settings.MAX_NEWS_IN_DIGEST]
    logger.info("TG digest: %d items (from %d posts, %d junk skipped)",
                len(items), len(batch), len(junk))

    # LLM ответила корректно (даже если items пуст) → посты обработаны
    return SummaryResult(items=items, consumed=batch + junk)


# ── Форматирование для Telegram ─────────────────────────────────

def _he(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_IMP_EMOJI = {10: "🔴", 9: "🔴", 8: "🟠", 7: "🟠", 6: "🟡", 5: "🟡"}


def _item_html(item: DigestItem) -> str:
    emoji = _IMP_EMOJI.get(item.importance, "🟢")

    lines = [f"{emoji} <b>{_he(item.title)}</b>", _he(item.summary)]
    if item.why:
        lines.append(f"<b>Почему важно:</b> {_he(item.why)}")
    if item.framing:
        lines.append(f"<b>Разные взгляды:</b> <i>{_he(item.framing)}</i>")

    link = ""
    if item.url.startswith(("http://", "https://")):
        link = f' | <a href="{html_lib.escape(item.url, quote=True)}">Читать →</a>'
    lines.append(f"<i>📣 {_he(item.channel)}</i>{link}")
    return "\n".join(lines)


def format_digest_message(
    items: list[DigestItem],
    api_error: Optional[str] = None,
    lang: str = "ru",
) -> str:
    blocks: list[str] = []
    if items:
        blocks.append("📱 <b>Из ваших каналов</b>")
        blocks.extend(_item_html(item) for item in items)
    if api_error:
        blocks.append(f"⚠️ <i>{_he(api_error)}</i>")

    if not blocks:
        return "📭 Новостей нет — всё тихо." if lang == "ru" else "📭 No news — all quiet."

    if items:
        provider = settings.LLM_PROVIDER.upper()
        model_short = settings.LLM_MODEL.split("/")[-1]
        blocks.append(f"🤖 <i>{provider} · {_he(model_short)}</i>")

    # Блоки отделены пустой строкой — по ней _split_message режет сообщение
    return "\n\n".join(blocks)
