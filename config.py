import os
import secrets
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _normalize_database_url(raw_url: str | None, instance_dir: Path) -> str:
    if raw_url and raw_url.strip():
        url = raw_url.strip()
        if url.startswith("postgres://"):
            return "postgresql://" + url[len("postgres://") :]
        return url
    db_path = (instance_dir / "client_hunter.db").resolve()
    return f"sqlite:///{db_path.as_posix()}"


def _resolve_secret_key(instance_dir: Path) -> str:
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key and env_key != "replace-with-a-long-random-secret-key":
        return env_key
    secret_file = instance_dir / ".flask_secret"
    try:
        instance_dir.mkdir(parents=True, exist_ok=True)
        if secret_file.exists():
            stored = secret_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        generated = secrets.token_hex(32)
        secret_file.write_text(generated, encoding="utf-8")
        return generated
    except OSError:
        return secrets.token_hex(32)


class Config:
    BASE_DIR = BASE_DIR
    INSTANCE_DIR = BASE_DIR / "instance"
    UPLOAD_FOLDER = str(INSTANCE_DIR / "uploads")
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB upload cap

    SECRET_KEY = _resolve_secret_key(INSTANCE_DIR)
    ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme123")

    SQLALCHEMY_DATABASE_URI = _normalize_database_url(
        os.environ.get("DATABASE_URL"), INSTANCE_DIR
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
    }

    ENABLE_SCHEDULER = os.environ.get("ENABLE_SCHEDULER", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    DEFAULT_TIMEZONE = os.environ.get("DEFAULT_TIMEZONE", "America/New_York")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(days=7)

    # Initial fallback defaults loaded into AppSetting if DB values aren't set yet
    INITIAL_ENV_SETTINGS = {
        "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
        "openai_api_key": os.environ.get("OPENAI_API_KEY", ""),
        "brevo_api_key": os.environ.get("BREVO_API_KEY", ""),
        "serper_api_key": os.environ.get("SERPER_API_KEY", ""),
        "outscraper_api_key": os.environ.get("OUTSCRAPER_API_KEY", ""),
        "google_cse_api_key": os.environ.get("GOOGLE_CSE_API_KEY", ""),
        "google_cse_cx": os.environ.get("GOOGLE_CSE_CX", ""),
        "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", ""),
        "whatsapp_phone": os.environ.get("WHATSAPP_PHONE", ""),
        "whatsapp_api_key": os.environ.get("WHATSAPP_API_KEY", ""),
        "ntfy_topic": os.environ.get("NTFY_TOPIC", ""),
        "brevo_webhook_secret": os.environ.get("BREVO_WEBHOOK_SECRET", ""),
        "default_timezone": os.environ.get("DEFAULT_TIMEZONE", "America/New_York"),
    }
