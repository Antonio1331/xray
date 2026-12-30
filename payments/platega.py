"""Platega payment interface for the moderation-safe checkout flow.

With PLATEGA_ENABLED=false this module is a local stub and never contacts the
payment provider. The live request can be added here after merchant approval.
"""

from dataclasses import dataclass
import logging

from config import config

logger = logging.getLogger(__name__)

PAYMENT_UNAVAILABLE_MESSAGE = (
    "Оплата через СБП временно недоступна — платёжная система проходит проверку. "
    "Попробуйте позже или обратитесь в поддержку."
)


@dataclass(frozen=True)
class PlategaPaymentResult:
    available: bool
    payment_url: str | None = None
    message: str = PAYMENT_UNAVAILABLE_MESSAGE


async def create_platega_payment(
    user_id: int,
    tariff_id: str,
    amount_rub: int,
    email: str,
    description: str,
) -> PlategaPaymentResult:
    """Return a safe stub while disabled; keep the future HTTP boundary here."""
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

    # TODO after moderation: POST to PLATEGA_API_URL using X-MerchantId and
    # X-Secret. Use POST /v2/transaction/process with paymentDetails,
    # description, return, failedUrl, payload and metadata.user_email/userId;
    # parse transactionId and redirect, then confirm only through a verified
    # Platega callback. Never create a transaction while PLATEGA_ENABLED=false.
    if not all((config.platega_merchant_id, config.platega_api_key, config.platega_api_url)):
        logger.warning("PLATEGA_ENABLED=true but Platega credentials or endpoint are missing")
    else:
        logger.warning("Live Platega HTTP request is intentionally not implemented before moderation")
    return PlategaPaymentResult(
        available=False,
        message="Оплата Platega будет подключена после прохождения модерации.",
    )
