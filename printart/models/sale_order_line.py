from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    printart_file_ids = fields.One2many(
        "printart.file", "sale_order_line_id",
        string="Printart files",
    )
    printart_file_count = fields.Integer(
        compute="_compute_printart_file_count",
        string="# files",
    )

    @api.depends("printart_file_ids", "printart_file_ids.state")
    def _compute_printart_file_count(self):
        # Only count files that are linked (not soft-deleted / orphaned).
        for line in self:
            line.printart_file_count = sum(
                1 for f in line.printart_file_ids if f.state == "linked"
            )

    # --------------------------------------------------------------
    # UI hooks invoked by the per-row icon buttons in the order_line list
    # (upload / download / view) as well as by the widget on the nested form.
    # --------------------------------------------------------------
    def action_printart_upload(self):
        """Gate upload server-side, then return a client action that opens the
        browser-side upload dialog. The UI widget also performs local checks
        for fast feedback; this method is the authoritative policy boundary.
        """
        self.ensure_one()
        user = self.env.user
        if not user.has_group("printart.group_upload"):
            raise AccessError(_("You are not allowed to upload Printart files."))
        if self.order_id.state == "cancel":
            raise UserError(_("Cannot upload: the related sales order is cancelled."))
        return {
            "type": "ir.actions.client",
            "tag": "printart_open_upload_dialog",
            "params": {"sol_id": self.id, "label": self.name or ""},
        }

    def _printart_latest_file(self):
        """Most recent linked file for this line, if any."""
        self.ensure_one()
        return self.env["printart.file"].search(
            [
                ("sale_order_line_id", "=", self.id),
                ("state", "=", "linked"),
            ],
            order="uploaded_at desc, id desc",
            limit=1,
        )

    def action_printart_download(self):
        """Download the most recent linked file for this line.

        Row-level shortcut for the common "one file per line" case. Delegates
        to ``printart.file.action_download_original`` which owns all policy
        checks (production group, NAS availability, etc.).
        """
        self.ensure_one()
        pf = self._printart_latest_file()
        if not pf:
            raise UserError(_("No file is linked to this order line yet."))
        # action_download_original enforces the production group and returns
        # a client action that runs the authenticated fetch + save.
        return pf.action_download_original()

    def action_printart_view(self):
        """Open the order line's file(s): form if one, list if many,
        upload dialog if none (convenience)."""
        self.ensure_one()
        files = self.env["printart.file"].search(
            [
                ("sale_order_line_id", "=", self.id),
                ("state", "=", "linked"),
            ],
            order="uploaded_at desc, id desc",
        )
        if not files:
            return self.action_printart_upload()
        if len(files) == 1:
            return {
                "type": "ir.actions.act_window",
                "name": _("Printart file"),
                "res_model": "printart.file",
                "view_mode": "form",
                "res_id": files.id,
                "target": "current",
            }
        return {
            "type": "ir.actions.act_window",
            "name": _("Printart files — %s") % (self.name or ""),
            "res_model": "printart.file",
            "view_mode": "list,form",
            "domain": [("id", "in", files.ids)],
            "target": "current",
        }
