"""POST /printart/sol/<sol_id>/link-file

Called by the browser immediately after the gateway's `finalize` returns the
file_id. Creates the printart.file row and links it to the SOL. Requires an
Odoo session and the upload group; the browser's token was the gateway's
check, this is ours.

Idempotent: if a printart.file with the same gateway file_id already exists,
the request is a no-op and returns the existing record's id.
"""
import logging

from odoo import _
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import Controller, request, route

_logger = logging.getLogger(__name__)


def _require(body, key):
    val = body.get(key)
    if val in (None, "", False):
        raise ValidationError(_("Missing required field: %s") % key)
    return val


class PrintartLinkController(Controller):
    @route(
        "/printart/sol/<int:sol_id>/link-file",
        type="json", auth="user", methods=["POST"],
    )
    def link_file(self, sol_id, **body):
        env = request.env
        user = env.user

        if not user.has_group("printart.group_upload"):
            raise AccessError(_("You are not allowed to upload Printart files."))

        sol = env["sale.order.line"].browse(sol_id)
        sol.check_access("read")
        if not sol.exists():
            raise UserError(_("Sales order line not found."))

        file_id = _require(body, "file_id")
        checksum = _require(body, "checksum_sha256")
        size_bytes = _require(body, "size_bytes")
        original_filename = _require(body, "original_filename")
        mime_type = body.get("mime_type") or ""
        gateway_version = body.get("gateway_version") or ""
        request_id_upload = body.get("request_id_upload") or ""
        duplicate_of_file_id = body.get("duplicate_of") or ""

        # Dedup at the Odoo side: if another row already references this
        # gateway file_id, return it instead of creating a duplicate.
        PrintartFile = env["printart.file"]
        existing = PrintartFile.search([("file_id", "=", file_id)], limit=1)
        if existing:
            _logger.info(
                "printart.link_file idempotent hit user=%s sol=%s file_id=%s",
                user.id, sol.id, file_id,
            )
            return {
                "id": existing.id,
                "file_id": existing.file_id,
                "created": False,
            }

        duplicate_of = False
        if duplicate_of_file_id:
            dup = PrintartFile.search([("file_id", "=", duplicate_of_file_id)], limit=1)
            duplicate_of = dup.id if dup else False

        try:
            size_int = int(size_bytes)
        except (TypeError, ValueError):
            raise ValidationError(_("size_bytes must be an integer number of bytes."))

        pf = PrintartFile.sudo().create({
            "file_id": file_id,
            "original_filename": original_filename,
            "checksum_sha256": checksum,
            "mime_type": mime_type,
            "size_bytes": size_int,
            "gateway_version": gateway_version,
            "preview_status": "pending",
            "state": "linked",
            "nas_available": True,
            "sale_order_id": sol.order_id.id,
            "sale_order_line_id": sol.id,
            "uploaded_by_id": user.id,
            "request_id_upload": request_id_upload,
            "duplicate_of_id": duplicate_of,
        })
        # message_post runs as the real user so chatter attributes correctly.
        pf.with_user(user).message_post(
            body=_("Uploaded via gateway. Size: %(size)s bytes; checksum: %(sum)s.")
            % {"size": size_int, "sum": checksum[:12] + "…"}
        )

        # Drain any gateway webhooks that arrived before this row existed.
        applied = env["printart.webhook_pending"].sudo()._consume_for_file(pf)

        _logger.info(
            "printart.link_file created user=%s sol=%s file_id=%s odoo_id=%s drained=%s",
            user.id, sol.id, file_id, pf.id, applied,
        )
        return {
            "id": pf.id,
            "file_id": pf.file_id,
            "created": True,
            "buffered_events_applied": applied,
        }
