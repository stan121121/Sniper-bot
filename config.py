from pydantic_settings import BaseSettings, SettingsConfigDict

# OpenAI-совместимые endpoints поддерживаемых провайдеров
_PROVIDER_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "deepseek": "https://api.deepseek.com",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}


class Settings(BaseSettings):
    # Railway/Heroku подкидывают кучу системных переменных (RAILWAY_*),
    # поэтому extra="ignore", иначе валидация упадёт.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Telegram
    BOT_TOKEN: str

    # ── LLM Provider (выбор провайдера и модели) ──────────────────
    # Допустимые значения: "gemini", "deepseek", "qwen", "openrouter"
    LLM_PROVIDER: str = "deepseek"

    # Название основной модели (зависит от провайдера)
    # DeepSeek: "deepseek-chat" (V3, быстрый и дешёвый) / "deepseek-reasoner" (R1)
    LLM_MODEL: str = "deepseek-chat"

    # Резервная модель (для fallback при 503/429).
    # Если совпадает с LLM_MODEL — fallback-ветка просто пропускается.
    LLM_FALLBACK_MODEL: str = "deepseek-chat"

    # ── API Ключи (используется только ключ выбранного провайдера) ──
    GEMINI_API_KEY: str = ""
    DEEPSEEK_API_KEY: str = ""
    QWEN_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""

    # ── Настройки Retry / Fallback ──────────────────────────────
    LLM_MAX_RETRIES: int = 5
    LLM_RETRY_DELAY: float = 2.0

    # ── Часовой пояс для расписания ─────────────────────────────
    TIMEZONE: str = "Europe/Moscow"

    # ── Дайджест ────────────────────────────────────────────────
    # Интервал резервного дайджеста для пользователей БЕЗ расписания
    DEFAULT_DIGEST_INTERVAL_HOURS: int = 4
    POSTS_PER_CHANNEL: int = 20
    MAX_NEWS_IN_DIGEST: int = 15
    MAX_POSTS_TO_AI: int = 70
    POST_TEXT_LIMIT: int = 500
    DIGEST_LANGUAGE: str = "ru"

    # Путь к SQLite. На Railway без Volume файл теряется при каждом деплое!
    # Смонтируй Volume (например в /data) и задай DB_PATH=/data/bot_data.db
    DB_PATH: str = "bot_data.db"

    # ── Окно выборки постов ─────────────────────────────────────
    # Окно считается от времени последнего успешного дайджеста пользователя.
    # Дубли отсекает seen_posts, поэтому окно можно брать с запасом.
    FIRST_DIGEST_LOOKBACK_HOURS: int = 24   # если дайджестов ещё не было
    MIN_LOOKBACK_HOURS: float = 1.0         # нижняя граница окна
    MAX_LOOKBACK_HOURS: int = 48            # верхняя граница окна

    # ── Планировщик ─────────────────────────────────────────────
    DIGEST_CONCURRENCY: int = 3     # сколько дайджестов собирать параллельно
    TICK_CATCHUP_MINUTES: int = 5   # сколько пропущенных минут догонять после лага

    # ── Очистка БД ──────────────────────────────────────────────
    SEEN_RETENTION_DAYS: int = 30

    # ── Хелперы для получения конфигурации провайдера ────────────
    def provider_name(self) -> str:
        provider = self.LLM_PROVIDER.strip().lower()
        if provider not in _PROVIDER_BASE_URLS:
            raise ValueError(
                f"Неизвестный LLM_PROVIDER '{self.LLM_PROVIDER}'. "
                f"Допустимо: {', '.join(_PROVIDER_BASE_URLS)}."
            )
        return provider

    def get_api_key(self) -> str:
        provider = self.provider_name()
        key = getattr(self, f"{provider.upper()}_API_KEY", "")
        if not key:
            raise ValueError(
                f"API key для провайдера '{provider}' не задан. "
                f"Установи {provider.upper()}_API_KEY."
            )
        return key

    def get_base_url(self) -> str:
        """Возвращает OpenAI-совместимый base_url для выбранного провайдера."""
        return _PROVIDER_BASE_URLS[self.provider_name()]


settings = Settings()
