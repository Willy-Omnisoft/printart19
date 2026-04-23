"""Controllers that mint JWTs for the browser to hand to the gateway.

Both endpoints require an authenticated Odoo session (`auth='user'`) and run
group + ACL checks *server-side* before signing anything. The UI deciding to
show a button is advisory; these controllers are the policy boundary.
"""
import logging

from odoo import _
from odoo.exceptions import AccessError, UserError
from odoo.http import Controller, request, route

from odoo.addons.printart.utils import jwt_helper

_logger = logging.getLogger(__name__)


def _base_url(env) -> str:
    return env["ir.config_parameter"].sudo().get_param(
        "printart.gateway_base_url", default=""
    ).rstrip("/")


def _mint_with_friendly_errors(mint_callable):
    """Run a mint function; translate JWT config/validation failures into a
    UserError whose message reaches the browser instead of a generic
    'Odoo Server Error'. The most common trigger is a missing or short
    ``printart.jwt_secret``; the message tells the admin exactly where to fix it.
    """
    try:
        return mint_callable()
    except jwt_helper.JWTConfigError as e:
        _logger.error("printart: JWT config error: %s", e)
        raise UserError(_(
            "Printart integration is not fully configured: %s\n\n"
            "Fix in Settings → Technical → Parameters → System Parameters:\n"
            "  • printart.jwt_secret  (must match the gateway's value; ≥ 32 bytes)\n"
            "  • printart.gateway_base_url  (e.g. http://localhost:8080)"
        ) % e) from e
    except jwt_helper.JWTValidationError as e:
        _logger.error("printart: JWT validation error during mint: %s", e)
        raise UserError(_("Printart token signing failed: %s") % e) from e


class PrintartTokenController(Controller):
    # ------------------------------------------------------------------
    # POST /printart/sol/<sol_id>/upload-token
    # ------------------------------------------------------------------
    @route(
        "/printart/sol/<int:sol_id>/upload-token",
        type="json", auth="user", methods=["POST"],
    )
    def upload_token(self, sol_id, **_kwargs):
        env = request.env
        user = env.user

        if not user.has_group("printart.group_upload"):
            raise AccessError(_("You are not allowed to upload Printart files."))

        # Reading the SOL through the user's environment enforces record rules.
        sol = env["sale.order.line"].browse(sol_id)
        sol.check_access("read")
        if not sol.exists():
            raise UserError(_("Sales order line not found."))

        # State guard: for now, reject on fully closed/cancelled SOs. Keep it
        # permissive in Phase 1 — deeper workflow rules can be added later.
        if sol.order_id.state in ("cancel",):
            raise UserError(_("Cannot upload: the related sales order is cancelled."))

        base = _base_url(env)
        if not base:
            raise UserError(_(
                "Printart gateway URL is not configured.\n"
                "Set 'printart.gateway_base_url' under Settings → Technical "
                "→ Parameters → System Parameters (e.g. http://localhost:8080)."
            ))

        token, ttl = _mint_with_friendly_errors(
            lambda: jwt_helper.mint_upload_token(
                env, user_id=user.id, so_id=sol.order_id.id, sol_id=sol.id,
            )
        )
        _logger.info(
            "printart.upload_token_minted user=%s so=%s sol=%s ttl=%s",
            user.id, sol.order_id.id, sol.id, ttl,
        )
        return {
            "token": token,
            "expires_in": ttl,
            "upload_url_base": f"{base}/api/v1/uploads",
            "allowed_mimes": [
                "image/jpeg", "image/png", "image/webp", "image/tiff", "application/pdf",
            ],
        }

    # ------------------------------------------------------------------
    # POST /printart/file/<file_id>/download-token
    # ------------------------------------------------------------------
    @route(
        "/printart/file/<string:file_id>/download-token",
        type="json", auth="user", methods=["POST"],
    )
    def download_token(self, file_id, **_kwargs):
        env = request.env
        user = env.user

        if not user.has_group("printart.group_production"):
            raise AccessError(_("You are not allowed to download original files."))

        pf = env["printart.file"].search([("file_id", "=", file_id)], limit=1)
        if not pf:
            raise UserError(_("File not found."))
        pf.check_access("read")

        if pf.state == "deleted" or not pf.nas_available:
            raise UserError(_("This file is no longer available for download."))
        if pf.sale_order_id and pf.sale_order_id.state == "cancel":
            raise UserError(_("The related sales order is cancelled."))

        base = _base_url(env)
        if not base:
            raise UserError(_(
                "Printart gateway URL is not configured.\n"
                "Set 'printart.gateway_base_url' in System Parameters."
            ))

        token, ttl = _mint_with_friendly_errors(
            lambda: jwt_helper.mint_download_token(
                env, user_id=user.id, file_id=pf.file_id,
            )
        )
        _logger.info(
            "printart.download_token_minted user=%s file_id=%s ttl=%s",
            user.id, pf.file_id, ttl,
        )
        return {
            "token": token,
            "expires_in": ttl,
            "download_url": f"{base}/api/v1/files/{pf.file_id}/download",
        }
