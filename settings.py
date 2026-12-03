"""Environment-based settings for the portfolio and order Telegram bot."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()


def _parse_admin_ids(raw_value: str) -> set[int]:
    result: set[int] = set()
    for item in raw_value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            result.add(int(item))
        except ValueError as exc:
            raise ValueError(
                f"ADMIN_IDS содержит некорректный Telegram ID: {item!r}. "
                "Укажите числовые ID через запятую."
            ) from exc
    return result


ADMIN_IDS = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))

# Render supplies RENDER_EXTERNAL_URL to web services. WEBHOOK_URL can override it.
WEBHOOK_BASE_URL = (
    os.getenv("WEBHOOK_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "10000"))


def normalize_database_url(raw_url: str) -> str:
    """Convert common PostgreSQL URLs to SQLAlchemy's psycopg 3 dialect."""
    raw_url = raw_url.strip()
    if raw_url.startswith("postgres://"):
        return "postgresql+psycopg://" + raw_url.removeprefix("postgres://")
    if raw_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + raw_url.removeprefix("postgresql://")
    return raw_url


_raw_database_url = os.getenv("DATABASE_URL", "").strip()
if _raw_database_url:
    DATABASE_URL = normalize_database_url(_raw_database_url)
else:
    DATA_DIR = BASE_DIR / "data"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATABASE_URL = f"sqlite:///{(DATA_DIR / 'bot.sqlite3').as_posix()}"
