import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

TARIFFS = {
    "single": {"title": "1 разбор", "rub": 49, "stars": 35, "credits": 1},
    "pack_5": {"title": "5 разборов (-19%)", "rub": 199, "stars": 130, "credits": 5},
    "pro_30d": {"title": "PRO / Безлимит на 30 дней", "rub": 499, "stars": 320, "credits": 0, "subscription_days": 30},
}
ALL_TARIFFS = TARIFFS
PRO_DAILY_LIMIT = 20


def _as_bool(value: str, default: bool = False) -> bool:
    if not value:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    bot_token: str = os.getenv("BOT_TOKEN", "").strip()
    bot_username: str = os.getenv("BOT_USERNAME", "xray_scanbot").lstrip("@").strip()
    admin_id: int = int(os.getenv("ADMIN_ID", "0") or "0")
    terms_url: str = os.getenv(
        "TERMS_URL", "https://telegra.ph/Polzovatelskoe-soglashenie-08-01-39"
    ).strip()
    privacy_url: str = os.getenv(
        "PRIVACY_URL", "https://telegra.ph/Politika-konfidencialnosti-08-01-83"
    ).strip()
    support_contact: str = (os.getenv("SUPPORT_CONTACT") or "@Senior_Antonn").strip()

    database_url: str = os.getenv("DATABASE_URL", "").strip()
    sqlite_path: str = os.getenv("SQLITE_PATH", "xray.db").strip()

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

    stars_price: int = int(os.getenv("STARS_PRICE", "35"))
    sbp_price_rub: int = int(os.getenv("SBP_PRICE_RUB", "49"))
    scan_cooldown_sec: int = int(os.getenv("SCAN_COOLDOWN_SEC", "15"))
    max_photo_bytes: int = int(os.getenv("MAX_PHOTO_BYTES", str(10 * 1024 * 1024)))

    rollypay_mock_mode: bool = _as_bool(os.getenv("ROLLYPAY_MOCK_MODE", "true"), default=True)
    rollypay_api_key: str = os.getenv("ROLLYPAY_API_KEY", "").strip()
    rollypay_webhook_secret: str = os.getenv("ROLLYPAY_WEBHOOK_SECRET", "").strip()
    rollypay_signature_header: str = os.getenv("ROLLYPAY_SIGNATURE_HEADER", "X-Signature").strip()
    rollypay_test_mode: bool = _as_bool(os.getenv("ROLLYPAY_TEST_MODE", "false"), default=False)

    platega_enabled: bool = _as_bool(os.getenv("PLATEGA_ENABLED", "false"), default=False)
    platega_merchant_id: str = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
    platega_api_key: str = os.getenv("PLATEGA_API_KEY", "").strip()
    platega_webhook_secret: str = os.getenv("PLATEGA_WEBHOOK_SECRET", "").strip()
    platega_api_url: str = (os.getenv("PLATEGA_API_URL") or "https://api.payplatform.cc").strip().rstrip("/")

    web_host: str = os.getenv("WEB_HOST", "0.0.0.0").strip()
    port: int = int(os.getenv("PORT", "8080"))

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))


config = Config()
