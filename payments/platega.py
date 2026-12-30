"""Platega adapter boundary.

Platega's merchant API fields and webhook signature scheme must be filled from
the credentials/integration instructions issued for this merchant account.
"""

from dataclasses import dataclass
import logging

from config import config, TARIFFS

logger = logging.getLogger(__name__)


@dataclass
class PlategaInvoiceResult:
    external_id: str
    pay_url: str | None
    is_mock: bool


async def _create_live_transaction(payload: dict) -> PlategaInvoiceResult:
    """TODO: map endpoint, auth headers and response fields from Platega docs.

    `payload` already contains `email`; keep it in the request when wiring the
    merchant API. Do not grant access from a redirect page; use a verified
    Platega server callback.
    """
    if not config.platega_api_key:
        raise RuntimeError("Для Platega LIVE задайте PLATEGA_API_KEY.")
    if not config.platega_api_url:
        raise RuntimeError("Добавьте endpoint Platega в PLATEGA_API_URL после получения инструкции.")
    logger.info("Platega live adapter is not mapped to merchant API fields yet")
    raise NotImplementedError("Подставьте поля запроса, авторизацию и ответ из инструкции Platega.")


async def create_platega_invoice(
    payment_id: int,
    tariff_code: str,
    amount_rub: int,
    email: str,
    description: str,
) -> PlategaInvoiceResult:
    tariff = TARIFFS.get(tariff_code)
    if not tariff or int(tariff["rub"]) != int(amount_rub):
        raise ValueError("Тариф или сумма Platega не совпадают с конфигурацией.")
    if not email or "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        raise ValueError("Для Platega нужен корректный email.")

    if config.platega_mock_mode:
        return PlategaInvoiceResult(
            external_id=f"mock_platega_{payment_id}",
            pay_url=None,
            is_mock=True,
        )

    # Keep these semantic fields when mapping to Platega's exact API schema.
    request_payload = {
        "order_id": str(payment_id),
        "amount": int(amount_rub),
        "currency": "RUB",
        "email": email,
        "description": description[:200],
        "tariff_code": tariff_code,
    }
    return await _create_live_transaction(request_payload)


def verify_platega_webhook(raw_body: bytes, headers: dict[str, str]) -> bool:
    """TODO: implement Platega's documented signature verification; fail closed."""
    return False
