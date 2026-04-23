"""Step 6 — server-side pieces behind the UI.

Tests cover what we can assert without a browser:
    * sale.order.line.printart_file_count computes correctly
    * sale.order.printart_file_count aggregates across lines
    * action_view_printart_files returns a correctly-scoped window action
    * action_printart_upload gates on group_upload
    * action_download_original gates on group_production
    * action_download_original returns client action with a valid token

JS components (upload dialog, download button) are not unit-tested here;
they are covered by the manual test script in the module README.
"""
import uuid
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.printart.services import gateway_client
from odoo.addons.printart.services.gateway_client import FetchedPreview
from odoo.addons.printart.utils import jwt_helper

TEST_SECRET = "test-secret-never-use-in-prod-please-xxxxxxxxxx"


@tagged("post_install", "-at_install")
class TestStep6UiServer(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ICP = cls.env["ir.config_parameter"].sudo()
        ICP.set_param("printart.jwt_secret", TEST_SECRET)
        ICP.set_param("printart.gateway_base_url", "http://gateway.test")
        ICP.set_param("printart.jwt_issuer", jwt_helper.ISSUER_ODOO)
        ICP.set_param("printart.jwt_audience", jwt_helper.ISSUER_GATEWAY)

        # A minimal product + SO + SOL for the tests.
        cls.product = cls.env["product.product"].create({"name": "Test print"})
        cls.partner = cls.env["res.partner"].create({"name": "Test partner"})
        cls.order = cls.env["sale.order"].create({
            "partner_id": cls.partner.id,
            "order_line": [
                (0, 0, {"product_id": cls.product.id, "product_uom_qty": 1}),
            ],
        })
        cls.sol = cls.order.order_line

        # Dedicated users for group-check tests.
        Users = cls.env["res.users"].with_context(no_reset_password=True)
        cls.user_basic = Users.create({
            "name": "Basic", "login": "printart_basic_user",
        })
        cls.user_upload = Users.create({
            "name": "Uploader", "login": "printart_upload_user",
            "groups_id": [(4, cls.env.ref("printart.group_upload").id)],
        })
        cls.user_production = Users.create({
            "name": "Production", "login": "printart_production_user",
            "groups_id": [(4, cls.env.ref("printart.group_production").id)],
        })

    # ------------------------------------------------------------------
    # Count fields
    # ------------------------------------------------------------------
    def _link(self, extra=None):
        vals = {
            "file_id": str(uuid.uuid4()),
            "original_filename": "x.pdf",
            "checksum_sha256": "a" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 100,
            "gateway_version": "0.1.0",
            "preview_status": "ready",
            "state": "linked",
            "sale_order_id": self.order.id,
            "sale_order_line_id": self.sol.id,
        }
        if extra:
            vals.update(extra)
        return self.env["printart.file"].sudo().create(vals)

    def test_counts_reflect_linked_files_only(self):
        self._link()
        self._link()
        orphan = self._link()
        orphan.sudo().write({"state": "orphaned"})
        deleted = self._link()
        deleted.sudo().write({"state": "deleted"})

        self.sol.invalidate_recordset()
        self.order.invalidate_recordset()
        self.assertEqual(self.sol.printart_file_count, 2)
        self.assertEqual(self.order.printart_file_count, 2)

    def test_order_count_aggregates_across_lines(self):
        # Add a second line and attach files to it.
        sol2 = self.env["sale.order.line"].create({
            "order_id": self.order.id,
            "product_id": self.product.id,
            "product_uom_qty": 1,
        })
        self._link()
        self._link({"sale_order_line_id": sol2.id})
        self.order.invalidate_recordset()
        self.assertEqual(self.order.printart_file_count, 2)

    # ------------------------------------------------------------------
    # action_view_printart_files: correctly scoped window action
    # ------------------------------------------------------------------
    def test_action_view_printart_files(self):
        self._link()
        action = self.order.action_view_printart_files()
        self.assertEqual(action["res_model"], "printart.file")
        self.assertIn(("sale_order_id", "=", self.order.id), action["domain"])
        self.assertIn(("state", "=", "linked"), action["domain"])

    # ------------------------------------------------------------------
    # action_printart_upload: server-side group gate
    # ------------------------------------------------------------------
    def test_upload_action_denied_without_group(self):
        with self.assertRaises(AccessError):
            self.sol.with_user(self.user_basic).action_printart_upload()

    def test_upload_action_returns_client_action_for_group_member(self):
        action = self.sol.with_user(self.user_upload).action_printart_upload()
        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(action["tag"], "printart_open_upload_dialog")
        self.assertEqual(action["params"]["sol_id"], self.sol.id)

    def test_upload_action_rejects_cancelled_order(self):
        self.order.sudo().action_cancel() if hasattr(self.order, "action_cancel") else None
        # Force state just in case the helper signature differs across Odoo minor versions.
        self.order.sudo().write({"state": "cancel"})
        with self.assertRaises(UserError):
            self.sol.with_user(self.user_upload).action_printart_upload()

    # ------------------------------------------------------------------
    # action_download_original: group + state gates + token shape
    # ------------------------------------------------------------------
    def test_download_action_denied_without_production_group(self):
        pf = self._link()
        with self.assertRaises(AccessError):
            pf.with_user(self.user_upload).action_download_original()
        with self.assertRaises(AccessError):
            pf.with_user(self.user_basic).action_download_original()

    def test_download_action_denied_when_nas_missing(self):
        pf = self._link({"nas_available": False})
        with self.assertRaises(UserError):
            pf.with_user(self.user_production).action_download_original()

    def test_download_action_denied_when_not_linked(self):
        pf = self._link({"state": "orphaned"})
        with self.assertRaises(UserError):
            pf.with_user(self.user_production).action_download_original()

    def test_download_action_returns_valid_client_action(self):
        pf = self._link()
        action = pf.with_user(self.user_production).action_download_original()
        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(action["tag"], "printart_download_action")

        params = action["params"]
        self.assertIn("token", params)
        self.assertIn("url", params)
        self.assertIn(pf.file_id, params["url"])
        self.assertEqual(params["filename"], pf.original_filename)

        # Verify the minted token is actually a download-scoped JWT for this file.
        import jwt as pyjwt
        claims = pyjwt.decode(
            params["token"], TEST_SECRET,
            algorithms=[jwt_helper.ALGORITHM],
            issuer=jwt_helper.ISSUER_ODOO,
            audience=jwt_helper.ISSUER_GATEWAY,
        )
        self.assertEqual(claims["scope"], "download")
        self.assertEqual(claims["file_id"], pf.file_id)
        self.assertEqual(claims["sub"], str(self.user_production.id))

    # ------------------------------------------------------------------
    # Row-level SOL actions (Step 6.1 — inline buttons in order_line list)
    # ------------------------------------------------------------------
    def test_sol_download_action_errors_without_file(self):
        """Row download on a line with no files → UserError."""
        with self.assertRaises(UserError):
            self.sol.with_user(self.user_production).action_printart_download()

    def test_sol_download_action_delegates_to_file(self):
        """Row download on a line with a file returns the same client action
        that printart.file.action_download_original would return."""
        pf = self._link()
        action = self.sol.with_user(self.user_production).action_printart_download()
        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(action["tag"], "printart_download_action")
        self.assertIn(pf.file_id, action["params"]["url"])

    def test_sol_view_with_no_file_opens_upload_dialog(self):
        """Row view on a line with no files falls back to the upload dialog."""
        action = self.sol.with_user(self.user_upload).action_printart_view()
        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(action["tag"], "printart_open_upload_dialog")

    def test_sol_view_with_one_file_opens_form(self):
        pf = self._link()
        action = self.sol.with_user(self.user_upload).action_printart_view()
        self.assertEqual(action["type"], "ir.actions.act_window")
        self.assertEqual(action["res_model"], "printart.file")
        self.assertEqual(action["res_id"], pf.id)

    def test_sol_view_with_many_files_opens_filtered_list(self):
        a = self._link()
        b = self._link()
        action = self.sol.with_user(self.user_upload).action_printart_view()
        self.assertEqual(action["type"], "ir.actions.act_window")
        self.assertEqual(action["res_model"], "printart.file")
        self.assertIn("list", action["view_mode"])
        self.assertEqual(set(action["domain"][0][2]), {a.id, b.id})
