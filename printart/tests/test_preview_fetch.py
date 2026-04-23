"""Step 5 — preview bytes ingestion into Odoo.

These tests mock out the HTTP transport in ``gateway_client.fetch_preview`` so
they are hermetic (no gateway required). A real end-to-end test lives in the
gateway's ``scripts/smoke.sh`` + manual steps documented in the module README.
"""
import uuid
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.printart.services import gateway_client
from odoo.addons.printart.services.gateway_client import FetchedPreview, PreviewFetchError

TEST_SECRET = "test-secret-never-use-in-prod-please-xxxxxxxxxx"


@tagged("post_install", "-at_install")
class TestPreviewFetch(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ICP = cls.env["ir.config_parameter"].sudo()
        ICP.set_param("printart.jwt_secret", TEST_SECRET)
        ICP.set_param("printart.gateway_base_url", "http://gateway.test")

    def _make_pf(self, **overrides):
        vals = {
            "file_id": str(uuid.uuid4()),
            "original_filename": "x.pdf",
            "checksum_sha256": "a" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 100,
            "gateway_version": "0.1.0",
            "preview_status": "ready",
            "preview_width": 1600,
            "preview_height": 1200,
            "state": "linked",
            "nas_available": True,
        }
        vals.update(overrides)
        return self.env["printart.file"].sudo().create(vals)

    # -----------------------------------------------------------------
    # Happy path
    # -----------------------------------------------------------------
    def test_fetch_creates_main_and_thumb_attachments(self):
        pf = self._make_pf()
        returns = [
            FetchedPreview(content=b"main-bytes" * 10, mimetype="image/webp"),
            FetchedPreview(content=b"thumb-bytes" * 3, mimetype="image/webp"),
        ]
        with patch.object(gateway_client, "fetch_preview", side_effect=returns) as mock:
            pf._fetch_preview_bytes()
            self.assertEqual(mock.call_count, 2)
            called_variants = [c.kwargs.get("variant") for c in mock.call_args_list]
            self.assertEqual(called_variants, ["main", "thumb"])

        pf.invalidate_recordset()
        self.assertTrue(pf.preview_attachment_id)
        self.assertTrue(pf.thumb_attachment_id)
        self.assertEqual(pf.preview_attachment_id.mimetype, "image/webp")
        self.assertEqual(pf.preview_attachment_id.res_model, "printart.file")
        self.assertEqual(pf.preview_attachment_id.res_id, pf.id)
        self.assertFalse(pf.preview_fetch_last_error)
        self.assertTrue(pf.last_reconcile_at)

    # -----------------------------------------------------------------
    # Idempotency: second call is a no-op
    # -----------------------------------------------------------------
    def test_fetch_is_idempotent_when_attachments_exist(self):
        pf = self._make_pf()
        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"main", mimetype="image/webp"),
                FetchedPreview(content=b"thumb", mimetype="image/webp"),
            ]
            pf._fetch_preview_bytes()
        first_main_id = pf.preview_attachment_id.id
        first_thumb_id = pf.thumb_attachment_id.id

        with patch.object(gateway_client, "fetch_preview") as mock:
            pf._fetch_preview_bytes()  # no force
            self.assertEqual(
                mock.call_count, 0,
                "second call with both attachments present must not hit the gateway",
            )

        pf.invalidate_recordset()
        self.assertEqual(pf.preview_attachment_id.id, first_main_id)
        self.assertEqual(pf.thumb_attachment_id.id, first_thumb_id)

    # -----------------------------------------------------------------
    # force=True replaces atomically (new created before old unlinked)
    # -----------------------------------------------------------------
    def test_force_replaces_attachments_and_unlinks_old(self):
        pf = self._make_pf()
        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"main-v1", mimetype="image/webp"),
                FetchedPreview(content=b"thumb-v1", mimetype="image/webp"),
            ]
            pf._fetch_preview_bytes()
        old_main_id = pf.preview_attachment_id.id
        old_thumb_id = pf.thumb_attachment_id.id

        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"main-v2", mimetype="image/webp"),
                FetchedPreview(content=b"thumb-v2", mimetype="image/webp"),
            ]
            pf._fetch_preview_bytes(force=True)

        pf.invalidate_recordset()
        self.assertNotEqual(pf.preview_attachment_id.id, old_main_id)
        self.assertNotEqual(pf.thumb_attachment_id.id, old_thumb_id)
        self.assertFalse(
            self.env["ir.attachment"].browse(old_main_id).exists(),
            "old main attachment must be unlinked after replacement",
        )
        self.assertFalse(self.env["ir.attachment"].browse(old_thumb_id).exists())
        self.assertEqual(pf.preview_attachment_id.raw, b"main-v2")

    # -----------------------------------------------------------------
    # Failure preserves state + records last_error + is recoverable
    # -----------------------------------------------------------------
    def test_fetch_failure_does_not_corrupt_state(self):
        pf = self._make_pf()
        with patch.object(gateway_client, "fetch_preview",
                          side_effect=PreviewFetchError("gateway unreachable")):
            pf._fetch_preview_bytes()  # MUST NOT raise

        pf.invalidate_recordset()
        self.assertFalse(pf.preview_attachment_id)
        self.assertFalse(pf.thumb_attachment_id)
        self.assertEqual(pf.preview_status, "ready",
                         "failed fetch must not undo the ready status")
        self.assertIn("gateway unreachable", pf.preview_fetch_last_error or "")
        self.assertTrue(pf.last_reconcile_at)

    def test_failure_is_recoverable_on_next_call(self):
        pf = self._make_pf()
        with patch.object(gateway_client, "fetch_preview",
                          side_effect=PreviewFetchError("temporary")):
            pf._fetch_preview_bytes()
        self.assertIn("temporary", pf.preview_fetch_last_error or "")

        # Simulate the gateway being back up.
        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"main", mimetype="image/webp"),
                FetchedPreview(content=b"thumb", mimetype="image/webp"),
            ]
            pf._fetch_preview_bytes()

        pf.invalidate_recordset()
        self.assertTrue(pf.preview_attachment_id)
        self.assertTrue(pf.thumb_attachment_id)
        self.assertFalse(pf.preview_fetch_last_error)

    # -----------------------------------------------------------------
    # Partial success: main ok, thumb failed
    # -----------------------------------------------------------------
    def test_partial_failure_records_error_but_keeps_main(self):
        pf = self._make_pf()

        def side_effect(env, file_id, *, variant, **_kw):
            if variant == "main":
                return FetchedPreview(content=b"main-ok", mimetype="image/webp")
            raise PreviewFetchError("thumb render missing")

        with patch.object(gateway_client, "fetch_preview", side_effect=side_effect):
            pf._fetch_preview_bytes()

        pf.invalidate_recordset()
        self.assertTrue(pf.preview_attachment_id)
        self.assertFalse(pf.thumb_attachment_id)
        self.assertIn("thumb render missing", pf.preview_fetch_last_error or "")

    # -----------------------------------------------------------------
    # Skips when preview_status is not ready
    # -----------------------------------------------------------------
    def test_skips_when_status_not_ready(self):
        pf = self._make_pf(preview_status="pending")
        with patch.object(gateway_client, "fetch_preview") as mock:
            pf._fetch_preview_bytes()
            self.assertEqual(mock.call_count, 0)

    # -----------------------------------------------------------------
    # Reconciliation helper
    # -----------------------------------------------------------------
    # -----------------------------------------------------------------
    # Composite readiness signal for UI
    # -----------------------------------------------------------------
    def test_preview_available_in_odoo_tracks_both_axes(self):
        """Composite field is True iff status=ready AND attachment present.

        This is the invariant Step 6 UI relies on — preview_status alone is
        not sufficient.
        """
        pf = self._make_pf(preview_status="pending")
        self.assertFalse(pf.preview_available_in_odoo,
                         "pending gateway status → not viewable")

        # Gateway says ready but bytes not fetched yet → still NOT viewable.
        pf.sudo().write({"preview_status": "ready"})
        pf.invalidate_recordset()
        self.assertFalse(
            pf.preview_available_in_odoo,
            "ready on gateway + no attachment must read as NOT viewable — "
            "this is the window reconciliation is meant to close",
        )

        # Now fetch succeeds.
        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"main", mimetype="image/webp"),
                FetchedPreview(content=b"thumb", mimetype="image/webp"),
            ]
            pf._fetch_preview_bytes()
        pf.invalidate_recordset()
        self.assertTrue(pf.preview_available_in_odoo)

        # Gateway re-renders: status flips back to processing. Composite → False
        # even though we still hold the (now stale) bytes locally.
        pf.sudo().write({"preview_status": "processing"})
        pf.invalidate_recordset()
        self.assertFalse(pf.preview_available_in_odoo)

        # Gateway declares ready again. Old bytes present → composite True.
        pf.sudo().write({"preview_status": "ready"})
        pf.invalidate_recordset()
        self.assertTrue(pf.preview_available_in_odoo)

        # Attachment deleted externally → composite False.
        pf.preview_attachment_id.unlink()
        pf.invalidate_recordset()
        self.assertFalse(pf.preview_available_in_odoo)

    def test_preview_available_in_odoo_is_searchable(self):
        """The composite field is stored, so tree-view filters / scheduled
        jobs can query it directly (e.g., 'all files with ready gateway but
        missing Odoo bytes')."""
        # Ready but not fetched.
        missing = self._make_pf(file_id=f"miss-{uuid.uuid4()}")
        # Ready AND fetched.
        complete = self._make_pf(file_id=f"comp-{uuid.uuid4()}")
        att = self.env["ir.attachment"].sudo().create({
            "name": "p.webp", "res_model": "printart.file", "res_id": complete.id,
            "raw": b"x", "mimetype": "image/webp",
        })
        complete.sudo().write({"preview_attachment_id": att.id})
        complete.invalidate_recordset()

        viewable = self.env["printart.file"].search([
            ("preview_available_in_odoo", "=", True),
            ("id", "in", [missing.id, complete.id]),
        ])
        self.assertIn(complete, viewable)
        self.assertNotIn(missing, viewable)

    def test_reconcile_finds_only_missing(self):
        # A: ready, no attachments → should be fetched
        missing = self._make_pf(file_id=f"miss-{uuid.uuid4()}")

        # B: complete — both attachments set → should be skipped
        complete = self._make_pf(file_id=f"comp-{uuid.uuid4()}")
        Attachment = self.env["ir.attachment"].sudo()
        main = Attachment.create({
            "name": "p.webp", "res_model": "printart.file", "res_id": complete.id,
            "raw": b"main", "mimetype": "image/webp",
        })
        thumb = Attachment.create({
            "name": "t.webp", "res_model": "printart.file", "res_id": complete.id,
            "raw": b"thumb", "mimetype": "image/webp",
        })
        complete.sudo().write({"preview_attachment_id": main.id, "thumb_attachment_id": thumb.id})

        # C: pending status → should be skipped even though attachments missing
        self._make_pf(file_id=f"pend-{uuid.uuid4()}", preview_status="pending")

        with patch.object(gateway_client, "fetch_preview") as mock:
            mock.side_effect = [
                FetchedPreview(content=b"m", mimetype="image/webp"),
                FetchedPreview(content=b"t", mimetype="image/webp"),
            ]
            attempted = self.env["printart.file"]._reconcile_missing_preview_bytes()

        self.assertGreaterEqual(attempted, 1)
        missing.invalidate_recordset()
        self.assertTrue(missing.preview_attachment_id)
        self.assertTrue(missing.thumb_attachment_id)
