import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)


class BigInteger(fields.Integer):
    """Postgres ``int8``-backed integer, for values that cannot safely fit in int4.

    Odoo's stock ``fields.Integer`` maps to Postgres ``int4`` (max ≈ 2.1 GB). File
    sizes routinely exceed that — the gateway accepts up to 10 GiB. ``int8`` covers
    up to ≈ 9.2 EB and keeps the value as a plain Python ``int`` end-to-end, so
    audit code never sees a float.

    Postgres can auto-cast ``numeric(20,0) → int8`` via the ``USING <col>::<type>``
    clause that Odoo's schema sync emits, so upgrading an existing column is safe
    provided the values are integral (zero-digit ``Float(digits=(20,0))`` already
    stored integers). Brand-new installs get ``int8`` directly.
    """
    type = "integer"
    _column_type = ("int8", "int8")


PREVIEW_STATUS_SELECTION = [
    ("pending", "Pending"),
    ("processing", "Processing"),
    ("ready", "Ready"),
    ("failed", "Failed"),
    ("unsupported", "Unsupported"),
]

STATE_SELECTION = [
    ("linked", "Linked"),
    ("orphaned", "Orphaned"),
    ("deleted", "Deleted"),
]


class PrintartFile(models.Model):
    _name = "printart.file"
    _description = "Printart file (linked to a production file stored on the local gateway)"
    _inherit = ["mail.thread"]
    _order = "uploaded_at desc, id desc"
    _rec_name = "original_filename"

    # ---- Identity ------------------------------------------------------
    # file_id is the gateway's UUID. Canonical cross-system identifier.
    file_id = fields.Char(
        string="File ID",
        required=True,
        index=True,
        copy=False,
        tracking=True,
        help="UUID assigned by the Printart gateway when the upload was finalized.",
    )
    original_filename = fields.Char(required=True, tracking=True)
    checksum_sha256 = fields.Char(size=64, required=True, index=True, tracking=True)
    mime_type = fields.Char(size=128)
    size_bytes = BigInteger(required=True, help="Original file size, in bytes.")
    gateway_version = fields.Char(size=32, tracking=True)

    # ---- Preview state (mirrors gateway) -------------------------------
    #
    # Two-axis readiness model — these are intentionally separate signals:
    #
    #   GATEWAY side:  preview_status       — is the preview rendered and
    #                                         serveable from the gateway?
    #   ODOO side:     preview_attachment_id — have we already pulled the
    #                                         bytes into Odoo's ir.attachment?
    #
    # They can legitimately disagree (ready on gateway, not yet fetched into
    # Odoo). The composite signal ``preview_available_in_odoo`` below is the
    # single value UI views must bind to. Never gate UI on preview_status alone.
    preview_status = fields.Selection(
        PREVIEW_STATUS_SELECTION,
        default="pending",
        required=True,
        tracking=True,
        index=True,
        help="Gateway-side rendering status. Does NOT imply Odoo has the bytes.",
    )
    preview_width = fields.Integer()
    preview_height = fields.Integer()
    preview_error_message = fields.Char(size=1024)
    # Step 5: populated when preview bytes fetch from the gateway fails. Cleared
    # on a subsequent successful fetch. The record is always recoverable — this
    # field only records *why* the last attempt didn't complete.
    preview_fetch_last_error = fields.Char(size=1024)

    # Populated by _fetch_preview_bytes (Step 5). Presence of
    # preview_attachment_id is the Odoo-side readiness signal.
    preview_attachment_id = fields.Many2one(
        "ir.attachment", string="Preview attachment", ondelete="set null",
        help="The main preview bytes after Odoo fetched them from the gateway. "
             "Until this is set, the preview is NOT visible to off-site users.",
    )
    thumb_attachment_id = fields.Many2one(
        "ir.attachment", string="Thumbnail attachment", ondelete="set null",
    )

    # Step 6 (UI): related Binary wrappers so form/list views can render the
    # attachment bytes via widget="image" without the view author needing to
    # know the ir.attachment id lookup.
    preview_image = fields.Binary(
        related="preview_attachment_id.raw",
        string="Preview image",
        readonly=True,
    )
    thumb_image = fields.Binary(
        related="thumb_attachment_id.raw",
        string="Thumbnail image",
        readonly=True,
    )

    # Composite readiness signal. **All UI bindings must use this field**, not
    # preview_status alone. Stored + indexed so list views can filter on it.
    preview_available_in_odoo = fields.Boolean(
        compute="_compute_preview_available_in_odoo",
        store=True,
        index=True,
        help="True iff the gateway declares preview ready AND Odoo has the "
             "main preview attached locally. Views must gate on this field; "
             "preview_status alone is insufficient because a ready gateway "
             "preview may not yet have been fetched.",
    )

    @api.depends("preview_status", "preview_attachment_id")
    def _compute_preview_available_in_odoo(self):
        for rec in self:
            rec.preview_available_in_odoo = (
                rec.preview_status == "ready" and bool(rec.preview_attachment_id)
            )

    # ---- Availability --------------------------------------------------
    nas_available = fields.Boolean(default=True, tracking=True)
    state = fields.Selection(
        STATE_SELECTION, default="linked", required=True, tracking=True, index=True
    )

    # ---- Linkage -------------------------------------------------------
    sale_order_id = fields.Many2one(
        "sale.order", string="Sales order", index=True, tracking=True, ondelete="set null"
    )
    sale_order_line_id = fields.Many2one(
        "sale.order.line", string="Sales order line", index=True, tracking=True, ondelete="set null"
    )
    duplicate_of_id = fields.Many2one("printart.file", string="Duplicate of", ondelete="set null")

    # ---- Provenance ----------------------------------------------------
    uploaded_by_id = fields.Many2one(
        "res.users", default=lambda self: self.env.user, required=True, tracking=True
    )
    uploaded_at = fields.Datetime(default=fields.Datetime.now, required=True)
    request_id_upload = fields.Char(size=64)
    last_webhook_at = fields.Datetime()
    last_reconcile_at = fields.Datetime()

    # Odoo 19: _sql_constraints is removed; use models.Constraint.
    _file_id_unique = models.Constraint(
        "UNIQUE(file_id)",
        "A printart.file with this file_id already exists.",
    )

    # ---- Lookup helpers (used by controllers) --------------------------
    @api.model
    def _find_by_file_id(self, file_id):
        """Return the single record with this gateway file_id or an empty set."""
        if not file_id:
            return self.browse()
        return self.sudo().search([("file_id", "=", file_id)], limit=1)

    # ---- Idempotent webhook appliers -----------------------------------
    # These are called from the webhook controller; they are intentionally
    # safe to call twice with the same payload.
    def _apply_preview_ready(self, payload):
        self.ensure_one()
        preview = (payload or {}).get("preview") or {}
        w = int(preview.get("width") or 0) or False
        h = int(preview.get("height") or 0) or False

        already_ready = (
            self.preview_status == "ready"
            and self.preview_width == (w or 0)
            and self.preview_height == (h or 0)
        )
        vals = {
            "last_webhook_at": fields.Datetime.now(),
        }
        if not already_ready:
            vals.update(
                preview_status="ready",
                preview_width=w or 0,
                preview_height=h or 0,
                preview_error_message=False,
                nas_available=True,
            )
        self.sudo().write(vals)
        if not already_ready:
            self.message_post(body=_("Gateway webhook: preview ready (%sx%s).") % (w, h))

        # Best-effort fetch of preview bytes. Swallows every exception: the
        # webhook's contract is just "status updated"; bytes can be filled in
        # by this call, by a retry, or by the reconciliation job. The state
        # remains correct in every failure mode.
        try:
            self._fetch_preview_bytes()
        except Exception as e:  # noqa: BLE001
            _logger.exception(
                "printart.file: unexpected fetch error for file_id=%s; "
                "reconciliation will retry",
                self.file_id,
            )
            self.sudo().write({"preview_fetch_last_error": str(e)[:1024]})

    def _apply_preview_failed(self, payload):
        self.ensure_one()
        reason = (payload or {}).get("reason") or "unknown"
        detail = (payload or {}).get("detail") or ""
        new_status = "unsupported" if reason == "unsupported" else "failed"
        message = (detail or reason)[:1024]

        already = self.preview_status == new_status and (self.preview_error_message or "") == message
        vals = {"last_webhook_at": fields.Datetime.now()}
        if not already:
            vals.update(preview_status=new_status, preview_error_message=message)
        self.sudo().write(vals)
        if not already:
            self.message_post(
                body=_("Gateway webhook: preview %s (%s).") % (new_status, message or reason)
            )

    def _apply_file_deleted(self, payload):
        self.ensure_one()
        cause = (payload or {}).get("cause") or "nas_missing"
        note = (payload or {}).get("note") or ""
        already = not self.nas_available
        vals = {"last_webhook_at": fields.Datetime.now(), "nas_available": False}
        self.sudo().write(vals)
        if not already:
            self.message_post(
                body=_("Gateway webhook: file marked unavailable on NAS (cause: %s). %s")
                % (cause, note)
            )

    # ---- Preview bytes fetch (Step 5) ----------------------------------
    def _fetch_preview_bytes(self, force=False):
        """Download preview + thumb from the gateway and attach to this record.

        **Idempotent.** When both attachments are already present and ``force``
        is False, this is a no-op. Retried webhooks produce zero side effects.

        **Atomic replacement when forced.** For ``force=True`` (used by
        admin "Regenerate") a new attachment is created *before* the old one is
        unlinked, so there is no window where the record has no bytes.

        **Never raises** for gateway-side errors. Records the reason in
        ``preview_fetch_last_error`` and leaves ``preview_status=ready`` so
        reconciliation (see ``_reconcile_missing_preview_bytes``) can retry.
        Unexpected exceptions (programming bugs) do propagate; callers wrap.
        """
        self.ensure_one()
        # Local import avoids pulling ``requests`` / services at module load time
        # (keeps the Odoo server startup path clean).
        from odoo.addons.printart.services import gateway_client  # noqa: PLC0415

        if self.preview_status != "ready":
            return  # only fetch when the gateway declares ready
        if not force and self.preview_attachment_id and self.thumb_attachment_id:
            return  # already complete

        errors: list[str] = []

        def _fetch(variant):
            try:
                return gateway_client.fetch_preview(self.env, self.file_id, variant=variant)
            except gateway_client.PreviewFetchError as e:
                errors.append(f"{variant}: {e}")
                return None

        Attachment = self.env["ir.attachment"].sudo()
        new_main = False
        new_thumb = False

        if force or not self.preview_attachment_id:
            got = _fetch("main")
            if got is not None:
                new_main = Attachment.create({
                    "name": f"preview_{self.file_id}.{_ext_for(got.mimetype)}",
                    "res_model": self._name,
                    "res_id": self.id,
                    "raw": got.content,
                    "mimetype": got.mimetype,
                    "description": f"Gateway preview (main) for {self.file_id}",
                })

        if force or not self.thumb_attachment_id:
            got = _fetch("thumb")
            if got is not None:
                new_thumb = Attachment.create({
                    "name": f"thumb_{self.file_id}.{_ext_for(got.mimetype)}",
                    "res_model": self._name,
                    "res_id": self.id,
                    "raw": got.content,
                    "mimetype": got.mimetype,
                    "description": f"Gateway preview (thumb) for {self.file_id}",
                })

        # Determine which (if any) old attachments to replace.
        old_main = self.preview_attachment_id if new_main else self.env["ir.attachment"]
        old_thumb = self.thumb_attachment_id if new_thumb else self.env["ir.attachment"]

        vals = {
            "last_reconcile_at": fields.Datetime.now(),
            "preview_fetch_last_error": "; ".join(errors)[:1024] or False,
        }
        if new_main:
            vals["preview_attachment_id"] = new_main.id
        if new_thumb:
            vals["thumb_attachment_id"] = new_thumb.id
        self.sudo().write(vals)

        # Unlink *after* write so if anything went sideways we hold the new
        # attachment id on the record already.
        (old_main | old_thumb).unlink()

        if new_main or new_thumb:
            self.message_post(
                body=_("Preview bytes fetched (main: %(m)s, thumb: %(t)s).") % {
                    "m": "ok" if new_main else ("failed" if force or not self.preview_attachment_id else "kept"),
                    "t": "ok" if new_thumb else ("failed" if force or not self.thumb_attachment_id else "kept"),
                }
            )
        elif errors:
            # No new attachment on either variant — state is "metadata ready,
            # bytes deferred." Log but don't spam chatter on every retry.
            _logger.info(
                "printart.file: preview fetch deferred for file_id=%s: %s",
                self.file_id, "; ".join(errors),
            )

    # ---- Reconciliation (hookable by Step 8's cron) --------------------
    @api.model
    def _reconcile_missing_preview_bytes(self, limit=100):
        """Scan for records that have ``preview_status=ready`` but missing
        attachment bytes (main or thumb), and try to fetch each.

        Returns the number of records attempted. Intended to be called from
        an ``ir.cron`` entry (added in Step 8) and safe to invoke manually.
        """
        domain = [
            ("preview_status", "=", "ready"),
            ("state", "=", "linked"),
            ("nas_available", "=", True),
            "|",
            ("preview_attachment_id", "=", False),
            ("thumb_attachment_id", "=", False),
        ]
        candidates = self.sudo().search(
            domain,
            limit=limit,
            # Oldest last-reconcile first; False (never tried) comes first.
            order="last_reconcile_at asc, id asc",
        )
        attempted = 0
        for pf in candidates:
            try:
                pf._fetch_preview_bytes()
                attempted += 1
            except Exception:  # noqa: BLE001
                _logger.exception(
                    "printart.file: reconcile fetch crashed for file_id=%s",
                    pf.file_id,
                )
        return attempted


    # ---- UI hook: mint a download JWT and return a client action (Step 6) --
    def action_download_original(self):
        """Called by the <widget name="printart_download_button"/> on the form.

        Re-enforces production-group membership server-side and the same
        availability checks as the controller. Returns a client action that the
        JS handler uses to do ``fetch()`` with the Authorization header and
        trigger a browser save — *never* embeds the token in a URL.
        """
        from odoo.exceptions import AccessError, UserError  # noqa: PLC0415
        from odoo.addons.printart.utils import jwt_helper  # noqa: PLC0415

        self.ensure_one()
        user = self.env.user
        if not user.has_group("printart.group_production"):
            raise AccessError(_("You are not allowed to download original files."))
        if self.state != "linked":
            raise UserError(_("This file is not currently linked."))
        if not self.nas_available:
            raise UserError(_("This file is marked unavailable on the NAS."))

        base = (
            self.env["ir.config_parameter"].sudo().get_param("printart.gateway_base_url") or ""
        ).rstrip("/")
        if not base:
            raise UserError(_("Gateway URL is not configured."))

        token, _ttl = jwt_helper.mint_download_token(
            self.env, user_id=user.id, file_id=self.file_id,
        )
        return {
            "type": "ir.actions.client",
            "tag": "printart_download_action",
            "params": {
                "token": token,
                "url": f"{base}/api/v1/files/{self.file_id}/download",
                "filename": self.original_filename,
            },
        }


_MIME_EXTENSIONS = {
    "image/webp": "webp",
    "image/jpeg": "jpg",
    "image/png": "png",
}


def _ext_for(mimetype: str) -> str:
    return _MIME_EXTENSIONS.get(mimetype, "bin")
