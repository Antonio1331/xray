"""Platega transaction API adapter."""

from dataclasses import dataclass
import hmac
import logging
from typing import Mapping
from urllib.parse import urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout

from config import config, TARIFFS

logger = logging.getLogger(__name__)

PAYMENT_UNAVAILABLE_MESSAGE = (
    "Оплата через СБП временно недоступна — платёжная система проходит проверку. "
    "Попробуйте позже или обратитесь в поддержку."
)


@dataclass(frozen=True)
class PlategaPaymentResult:
    available: bool
    payment_url: str | None = None
    transaction_id: str | None = None
    message: str = PAYMENT_UNAVAILABLE_MESSAGE


async def create_platega_payment(
    user_id: int,
    tariff_id: str,
    amount_rub: int,
    email: str,
    description: str,
) -> PlategaPaymentResult:
    """Create a Platega redirect when enabled; otherwise return a safe stub."""
    tariff = TARIFFS.get(tariff_id)
    if not tariff or int(tariff["rub"]) != int(amount_rub):
        raise ValueError("Тариф или сумма Platega не совпадают с конфигурацией.")
    if not email or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        raise ValueError("Для Platega нужен корректный email.")

    logger.info(
        "Platega checkout selected: tariff_id=%s amount_rub=%s user_id=%s email=%s enabled=%s",
        tariff_id,
        int(amount_rub),
        int(user_id),
        email,
        config.platega_enabled,
    )
    if not config.platega_enabled:
        return PlategaPaymentResult(available=False)
    if not config.platega_merchant_id or not config.platega_api_key:
        logger.error("PLATEGA_ENABLED=true but merchant credentials are missing")
        return PlategaPaymentResult(
            available=False,
            message="Оплата Platega пока не настроена. Попробуйте позже или обратитесь в поддержку.",
        )

    request_payload = {
        "paymentDetails": {"amount": int(amount_rub), "currency": "RUB"},
        "description": description[:200],
        "return": f"https://t.me/{config.bot_username}",
        "failedUrl": f"https://t.me/{config.bot_username}",
        "payload": f"{user_id}:{tariff_id}",
        "metadata": {"user_email": email, "userId": str(user_id)},
    }
    url = f"{config.platega_api_url.rstrip('/')}/v2/transaction/process"
    try:
        async with ClientSession(timeout=ClientTimeout(total=25)) as session:
            async with session.post(
                url,
                headers={
                    "X-MerchantId": config.platega_merchant_id,
                    "X-Secret": config.platega_api_key,
                    "Content-Type": "application/json",
                },
                json=request_payload,
            ) as response:
                try:
                    body = await response.json(content_type=None)
                except Exception:
                    body = {}
                if response.status < 200 or response.status >= 300:
                    trace_id = body.get("traceId") if isinstance(body, dict) else None
                    logger.error("Platega create payment failed: HTTP %s traceId=%s", response.status, trace_id or "-")
                    return PlategaPaymentResult(
                        available=False,
                        message="Не удалось открыть оплату Platega. Попробуйте позже или обратитесь в поддержку.",
                    )
    except (ClientError, TimeoutError) as exc:
        logger.error("Platega request failed: %s", type(exc).__name__)
        return PlategaPaymentResult(
            available=False,
            message="Не удалось открыть оплату Platega. Попробуйте позже или обратитесь в поддержку.",
        )

    if not isinstance(body, dict):
        return PlategaPaymentResult(available=False)
    transaction_id = str(body.get("transactionId") or "").strip()
    payment_url = str(body.get("redirect") or "").strip()
    parsed_url = urlparse(payment_url)
    if not transaction_id or parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        logger.error("Platega returned an invalid transaction response")
        return PlategaPaymentResult(available=False)
    return PlategaPaymentResult(
        available=True,
        payment_url=payment_url,
        transaction_id=transaction_id,
        message="",
    )


def verify_platega_webhook(headers: Mapping[str, str]) -> bool:
    """Check the Platega callback credentials using documented headers."""
    expected_secret = config.platega_webhook_secret or config.platega_api_key
    if not config.platega_merchant_id or not expected_secret:
        return False
    incoming = {str(key).casefold(): str(value) for key, value in headers.items()}
    merchant_id = incoming.get("x-merchantid", "")
    secret = incoming.get("x-secret", "")
    return bool(
        merchant_id
        and secret
        and hmac.compare_digest(merchant_id, config.platega_merchant_id)
        and hmac.compare_digest(secret, expected_secret)
    )
