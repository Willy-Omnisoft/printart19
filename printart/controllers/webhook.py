"""POST /printart/gateway/webhook

Inbound endpoint called by the gateway's webhook dispatcher. Auth is the
gateway-minted ``preview_callback`` JWT in the Authorization header.

Contract hardening (vs. the initial skeleton):

  1. **event_type is validated in both the JWT claim and the HTTP body, and they
     must match.** A mismatch or a missing body field is a 400 — fails closed.
     The gateway has been updated to mirror ``event_type`` into the payload.

  2. **When no matching ``printart.file`` exists yet**, the event is buffered in
     ``printart.webhook_pending`` and acknowledged with **202 Accepted**. The
     matching ``link-file`` controller drains the buffer at create time. No 404,
     no wasted gateway retries, no lost events.

Idempotency: semantic — re-applying the same event produces the same final
state on ``printart.file`` and posts no duplicate chatter. The ``jti`` UNIQUE
on ``printart.webhook_pending`` additionally prevents duplicate buffering of
the same gateway delivery if it retried before we linked.
"""
import json
import logging

from odoo.http import Controller, Response, request, route
from psycopg2.errors import UniqueViolation

from odoo.addons.printart.utils import jwt_helper

_logger = logging.getLogger(__name__)

KNOWN_EVENTS = ("preview_ready", "preview_failed", "file_deleted")


def _json(payload, status: int = 200) -> Response:
    return Response(
        json.dumps(payload),
        status=status,
        content_type="application/json",
    )


class PrintartWebhookController(Controller):
    @route(
        "/printart/gateway/webhook",
        type="http", auth="public", methods=["POST"], csrf=False, save_session=False,
    )
    def gateway_webhook(self, **_kwargs):
        env = request.env

        # ---- 1. AuthN: gateway-issued JWT ----
        auth = request.httprequest.headers.get("Authorization", "")
        if not auth.lower().startswith("bearer "):
            _logger.warning("printart.webhook missing bearer token")
            return _json({"error": "missing bearer token"}, status=401)

        token = auth.split(" ", 1)[1].strip()
        try:
            claims = jwt_helper.verify_gateway_token(env, token)
        except jwt_helper.JWTValidationError as e:
            _logger.warning("printart.webhook invalid token: %s", e)
            return _json({"error": "invalid token", "detail": str(e)}, status=401)
        except jwt_helper.JWTConfigError as e:
            _logger.error("printart.webhook config error: %s", e)
            return _json({"error": "server misconfigured"}, status=500)

        jwt_event = claims.get("event")

        # ---- 2. Body ----
        raw = request.httprequest.get_data(cache=False, as_text=True) or "{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            _logger.warning("printart.webhook bad JSON body: %s", e)
            return _json({"error": f"malformed json: {e}"}, status=400)

        # ---- 3. Event-type cross-check (JWT ↔ body) — fails closed ----
        body_event = payload.get("event_type")
        if not body_event:
            return _json(
                {"error": "missing event_type in body",
                 "hint": "The gateway must include event_type in the webhook payload."},
                status=400,
            )
        if jwt_event != body_event:
            _logger.warning(
                "printart.webhook event_type mismatch body=%r token=%r", body_event, jwt_event,
            )
            return _json(
                {"error": "event_type mismatch between body and token",
                 "body_event": body_event, "token_event": jwt_event},
                status=400,
            )
        if body_event not in KNOWN_EVENTS:
            return _json(
                {"error": "unknown event_type", "event_type": body_event,
                 "known": list(KNOWN_EVENTS)},
                status=400,
            )

        file_id = (payload.get("file_id") or claims.get("sub") or "").strip()
        if not file_id:
            return _json({"error": "missing file_id"}, status=400)

        event = body_event
        jti = claims.get("jti") or ""
        req_id = request.httprequest.headers.get("X-Request-Id", "") or ""

        # ---- 4. Locate record ----
        pf = env["printart.file"].sudo().search([("file_id", "=", file_id)], limit=1)

        # ---- 5a. Record does not exist yet → buffer, 202 Accepted ----
        if not pf:
            try:
                with env.cr.savepoint():
                    env["printart.webhook_pending"].sudo().create({
                        "file_id": file_id,
                        "event_type": event,
                        "payload_json": raw,
                        "jti": jti,
                        "request_id": req_id,
                    })
            except UniqueViolation:
                # This exact delivery (same jti) was already buffered — idempotent ack.
                pass
            _logger.info(
                "printart.webhook buffered event=%s file_id=%s jti=%s",
                event, file_id, jti,
            )
            return _json(
                {"accepted": True, "buffered": True,
                 "reason": "file_not_yet_linked", "file_id": file_id, "event": event},
                status=202,
            )

        # ---- 5b. Record exists → apply now ----
        try:
            if event == "preview_ready":
                pf._apply_preview_ready(payload)
            elif event == "preview_failed":
                pf._apply_preview_failed(payload)
            elif event == "file_deleted":
                pf._apply_file_deleted(payload)
        except Exception:  # noqa: BLE001
            _logger.exception("printart.webhook apply failed file_id=%s", file_id)
            return _json({"error": "internal error"}, status=500)

        _logger.info(
            "printart.webhook applied event=%s file_id=%s jti=%s request_id=%s",
            event, file_id, jti, req_id,
        )
        return _json(
            {"accepted": True, "buffered": False, "event": event, "file_id": file_id},
            status=200,
        )
