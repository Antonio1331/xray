import json
import logging
from typing import Awaitable, Callable
from aiohttp import web

from config import config
from db import db
from payments.rollypay import verify_webhook_signature

logger = logging.getLogger(__name__)


def build_web_app(on_paid: Callable[[int, int], Awaitable[None]]) -> web.Application:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": config.bot_username})

    async def rollypay_webhook(request: web.Request) -> web.Response:
        if not config.rollypay_mock_mode and not config.rollypay_webhook_secret:
            logger.error("ROLLYPAY_WEBHOOK_SECRET не задан — вебхук отклонён.")
            return web.json_response({"error": "webhook_not_configured"}, status=503)

        raw_body = await request.read()
        signature = request.headers.get(config.rollypay_signature_header, "")
        if not verify_webhook_signature(raw_body, signature):
            logger.warning("Отклонён вебхук с неверной подписью.")
            return web.json_response({"error": "invalid_signature"}, status=403)

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)

        # Сверь имена полей с документацией RollyPay при боевой интеграции
        try:
            order_id = int(payload["order_id"])
            status = str(payload["status"]).lower()
            paid_amount = int(payload["amount"])
            external_id = str(payload.get("external_id") or "") or None
        except (KeyError, TypeError, ValueError):
            return web.json_response({"error": "missing_fields"}, status=400)

        if status not in ("paid", "success", "succeeded"):
            return web.json_response({"ok": True, "ignored": True})

        order = await db.get_order(order_id)
        if not order:
            return web.json_response({"error": "order_not_found"}, status=404)

        if paid_amount < int(order["amount"]):
            logger.warning("Недоплата по заказу #%s: %s < %s", order_id, paid_amount, order["amount"])
            return web.json_response({"error": "amount_mismatch"}, status=400)

        updated = await db.mark_order_paid(order_id, external_id=external_id)
        if updated:
            await on_paid(updated["tg_id"], updated["analysis_id"])

        return web.json_response({"ok": True})

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/rollypay", rollypay_webhook)
    return app