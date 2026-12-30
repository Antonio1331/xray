import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable
from aiohttp import web

from config import config
from db import db
from payments.rollypay import verify_webhook_signature, TARIFF_ORDER_OFFSET
from payments.platega import verify_platega_webhook

logger = logging.getLogger(__name__)


def build_web_app(
    on_paid: Callable[[int, int], Awaitable[None]],
    on_tariff_paid: Callable[[int, str], Awaitable[None]] | None = None,
) -> web.Application:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": config.bot_username})

    async def rollypay_webhook(request: web.Request) -> web.Response:
        if not config.rollypay_mock_mode and not config.rollypay_webhook_secret:
            logger.error("ROLLYPAY_WEBHOOK_SECRET не задан — вебхук отклонён.")
            return web.json_response({"error": "webhook_not_configured"}, status=503)

        raw_body = await request.read()
        signature = request.headers.get(config.rollypay_signature_header, "")
        timestamp = request.headers.get("X-Timestamp", "")
        if not verify_webhook_signature(raw_body, signature, timestamp):
            logger.warning("Отклонён вебхук с неверной подписью.")
            return web.json_response({"error": "invalid_signature"}, status=403)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)

        # RollyPay sends payment_id/order_id/status/amount/currency for paid callbacks.
        try:
            status = str(payload["status"]).lower()
            paid_amount = Decimal(str(payload["amount"]))
            external_id = str(payload.get("external_id") or "") or None
            payment_id = str(payload["payment_id"]) if payload.get("payment_id") is not None else None
            order_id = int(payload["order_id"]) if payload.get("order_id") is not None else None
            currency = str(payload.get("currency") or "RUB").upper()
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return web.json_response({"error": "missing_fields"}, status=400)

        if status not in ("paid", "success", "succeeded"):
            return web.json_response({"ok": True, "ignored": True})

        # Tariff invoices may identify the local payment by payment_id or invoice external_id.
        tariff_payment = await db.get_payment("rollypay", payment_id) if payment_id else None
        if not tariff_payment and external_id:
            tariff_payment = await db.get_payment("rollypay", external_id)
        if not tariff_payment and payment_id is None and order_id is not None:
            if order_id >= TARIFF_ORDER_OFFSET:
                tariff_payment = await db.get_payment_by_id(order_id - TARIFF_ORDER_OFFSET)
        if tariff_payment:
            if tariff_payment["status"] == "paid":
                return web.json_response({"ok": True, "duplicate": True})
            if currency != "RUB" or paid_amount != Decimal(int(tariff_payment["amount"])):
                logger.warning("RollyPay tariff amount mismatch for payment #%s", tariff_payment["id"])
                return web.json_response({"error": "amount_mismatch"}, status=400)
            created = await db.grant_tariff(
                int(tariff_payment["user_id"]), tariff_payment["tariff_code"], "rollypay",
                tariff_payment["external_id"], int(tariff_payment["amount"]), tariff_payment["currency"],
            )
            if created and on_tariff_paid:
                await on_tariff_paid(int(tariff_payment["user_id"]), tariff_payment["tariff_code"])
            return web.json_response({"ok": True})

        if order_id is None:
            return web.json_response({"error": "missing_order_id"}, status=400)
        order = await db.get_order(order_id)
        if not order:
            return web.json_response({"error": "order_not_found"}, status=404)

        if paid_amount < Decimal(int(order["amount"])):
            logger.warning("Недоплата по заказу #%s: %s < %s", order_id, paid_amount, order["amount"])
            return web.json_response({"error": "amount_mismatch"}, status=400)

        updated = await db.mark_order_paid(order_id, external_id=external_id)
        if updated:
            await on_paid(updated["tg_id"], updated["analysis_id"])

        return web.json_response({"ok": True})

    async def platega_webhook(request: web.Request) -> web.Response:
        if not config.platega_enabled:
            return web.json_response({"error": "platega_disabled"}, status=503)
        if not verify_platega_webhook(request.headers):
            logger.warning("Platega callback rejected: invalid credentials")
            return web.json_response({"error": "invalid_credentials"}, status=403)
        try:
            payload = await request.json()
            external_id = str(payload["id"])
            status = str(payload["status"]).upper()
            amount = Decimal(str(payload["amount"]))
            currency = str(payload["currency"]).upper()
            local_reference = str(payload.get("payload") or "")
        except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
            return web.json_response({"error": "invalid_payload"}, status=400)

        if status != "CONFIRMED":
            return web.json_response({"ok": True, "ignored": True})
        payment = await db.get_payment("platega", external_id)
        if not payment:
            return web.json_response({"error": "payment_not_found"}, status=404)
        expected_reference = f"{payment['user_id']}:{payment['tariff_code']}"
        if local_reference != expected_reference:
            return web.json_response({"error": "payment_reference_mismatch"}, status=400)
        if currency != "RUB" or amount != Decimal(int(payment["amount"])):
            logger.warning("Platega amount mismatch for payment #%s", payment["id"])
            return web.json_response({"error": "amount_mismatch"}, status=400)

        created = await db.grant_tariff(
            int(payment["user_id"]),
            payment["tariff_code"],
            "platega",
            external_id,
            int(payment["amount"]),
            "RUB",
        )
        if created and on_tariff_paid:
            await on_tariff_paid(int(payment["user_id"]), payment["tariff_code"])
        return web.json_response({"ok": True, "duplicate": not created})

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/rollypay", rollypay_webhook)
    app.router.add_post("/webhook/platega", platega_webhook)
    return app
