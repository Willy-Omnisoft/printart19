from odoo import _, api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    printart_file_count = fields.Integer(
        compute="_compute_printart_file_count",
        string="# production files",
    )

    @api.depends("order_line.printart_file_ids", "order_line.printart_file_ids.state")
    def _compute_printart_file_count(self):
        for order in self:
            order.printart_file_count = sum(
                1
                for line in order.order_line
                for f in line.printart_file_ids
                if f.state == "linked"
            )

    def action_view_printart_files(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Printart files — %s") % self.name,
            "res_model": "printart.file",
            "view_mode": "list,form",
            "domain": [("sale_order_id", "=", self.id), ("state", "=", "linked")],
            "context": {"default_sale_order_id": self.id},
        }
