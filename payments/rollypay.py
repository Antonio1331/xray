from dataclasses import dataclass
import hashlib
import hmac
import logging

from config import config

logger = logging.getLogger(__name__)


@dataclass
class InvoiceResult:
    external_id: str
    pay_url: str | None
    is_mock: bool


async def create_sbp_invoice(order_id: int, amount_rub: int, description: str, user_id: int) -> InvoiceResult:
    """
    Создаёт счёт на оплату по СБП через RollyPay.
    Пока ROLLYPAY_MOCK_MODE=true или не задан ROLLYPAY_API_KEY — работает заглушка.
    """
    if config.rollypay_mock_mode or not config.rollypay_api_key:
        return InvoiceResult(
            external_id=f"mock_rp_{order_id}",
            pay_url=None,
            is_mock=True,
        )

    # TODO: После получения боевой документации RollyPay подставь сюда реальный
    # URL создания счёта, заголовки авторизации и поля JSON-запроса (order_id, amount_rub, description, webhook_url).
    logger.error("Боевой режим RollyPay включён, но эндпоинт API ещё не прописан.")
    raise NotImplementedError("Подставьте эндпоинт API из документации RollyPay.")


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    """Проверяет подпись HMAC-SHA256 вебхука (fail-closed: без секрета отклоняет всё)."""
    if not config.rollypay_webhook_secret:
        return False
    if not signature:
        return False
    expected = hmac.new(
        config.rollypay_webhook_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected.lower(), signature.strip().lower())