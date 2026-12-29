from dataclasses import dataclass
import hashlib
import hmac
import logging
import uuid
from decimal import Decimal

import aiohttp

from config import config, TARIFFS

logger = logging.getLogger(__name__)

TARIFF_ORDER_OFFSET = 1_000_000_000_000


@dataclass
class InvoiceResult:
    external_id: str
    pay_url: str | None
    is_mock: bool


async def create_sbp_invoice(order_id: int, amount_rub: int, description: str, user_id: int) -> InvoiceResult:
    """
    Создаёт счёт на оплату по СБП через RollyPay.
    В локальном MOCK-режиме возвращает тестовый счёт; иначе создаёт платёж в RollyPay API.
    """
    if config.rollypay_mock_mode:
        return InvoiceResult(
            external_id=f"mock_rp_{order_id}",
            pay_url=None,
            is_mock=True,
        )
    if not config.rollypay_api_key:
        raise RuntimeError("Для LIVE RollyPay задайте ROLLYPAY_API_KEY или включите ROLLYPAY_MOCK_MODE.")

    payload = {
        "amount": f"{Decimal(amount_rub):.2f}",
        "payment_currency": "RUB",
        "order_id": str(order_id),
        "description": description[:200],
    }
    if config.rollypay_test_mode:
        payload["test"] = True
    headers = {
        "Content-Type": "application/json",
        "X-API-Key": config.rollypay_api_key,
        "X-Nonce": str(uuid.uuid4()),
    }
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post("https://rollypay.io/api/v1/payments", headers=headers, json=payload) as response:
                data = await response.json(content_type=None)
                if response.status < 200 or response.status >= 300:
                    logger.error("RollyPay API returned HTTP %s", response.status)
                    raise RuntimeError("RollyPay не создал платёж.")
        payment_id = str(data.get("payment_id") or "")
        pay_url = str(data.get("pay_url") or "")
        if not payment_id or not pay_url:
            logger.error("RollyPay response did not contain payment_id/pay_url")
            raise RuntimeError("RollyPay вернул неполный ответ.")
        return InvoiceResult(external_id=payment_id, pay_url=pay_url, is_mock=False)
    except (aiohttp.ClientError, TimeoutError) as exc:
        logger.warning("RollyPay request failed: %s", type(exc).__name__)
        raise RuntimeError("RollyPay временно недоступен.") from exc


async def create_tariff_invoice(payment_id: int, tariff_code: str, description: str, user_id: int) -> InvoiceResult:
    """Create a RUB invoice for a configured tariff through the existing RollyPay adapter."""
    tariff = TARIFFS.get(tariff_code)
    if not tariff:
        raise ValueError("Неизвестный тариф RollyPay.")
    return await create_sbp_invoice(
        # Keep tariff order IDs outside the legacy orders sequence used by /webhook/rollypay.
        order_id=TARIFF_ORDER_OFFSET + payment_id,
        amount_rub=int(tariff["rub"]),
        description=description,
        user_id=user_id,
    )


def verify_webhook_signature(raw_body: bytes, signature: str, timestamp: str = "") -> bool:
    """Verify current timestamped RollyPay signature, with legacy body-only compatibility."""
    if not config.rollypay_webhook_secret:
        return False
    if not signature:
        return False
    signed_body = f"{timestamp}.".encode("ascii") + raw_body if timestamp else raw_body
    expected = hmac.new(config.rollypay_webhook_secret.encode("utf-8"), signed_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), signature.strip().lower())
