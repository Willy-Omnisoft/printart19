"""Tests for printart.webhook_pending — the buffer used when a gateway event
arrives before the matching printart.file has been link-file'd."""
import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.printart.services import gateway_client
from odoo.addons.printart.services.gateway_client import FetchedPreview


@tagged("post_install", "-at_install")
class TestWebhookPendingConsume(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Draining buffered preview_ready events triggers _apply_preview_ready →
        # _fetch_preview_bytes. Keep these tests hermetic by mocking transport.
        cls.env["ir.config_parameter"].sudo().set_param(
            "printart.gateway_base_url", "http://gateway.test",
        )
        cls.env["ir.config_parameter"].sudo().set_param(
            "printart.jwt_secret", "test-secret-never-use-in-prod-please-xxxxxxxxxx",
        )
        cls._fetch_patcher = patch.object(
            gateway_client, "fetch_preview",
            return_value=FetchedPreview(content=b"fake-preview", mimetype="image/webp"),
        )
        cls._fetch_patcher.start()
        cls.addClassCleanup(cls._fetch_patcher.stop)

    def _pending(self, file_id, event_type, payload, jti=None):
        return self.env["printart.webhook_pending"].sudo().create({
            "file_id": file_id,
            "event_type": event_type,
            "payload_json": json.dumps(payload),
            "jti": jti or str(uuid.uuid4()),
        })

    def test_consume_applies_preview_ready_in_order(self):
        fid = str(uuid.uuid4())
        # Two events for the same file_id; the newer should overwrite dimensions.
        self._pending(fid, "preview_ready",
                      {"event_type": "preview_ready", "file_id": fid,
                       "preview": {"width": 100, "height": 100}})
        self._pending(fid, "preview_ready",
                      {"event_type": "preview_ready", "file_id": fid,
                       "preview": {"width": 2000, "height": 1500}})

        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "x.pdf",
            "checksum_sha256": "a" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
        })
        applied = self.env["printart.webhook_pending"].sudo()._consume_for_file(pf)
        self.assertEqual(applied, 2)
        pf.invalidate_recordset()
        self.assertEqual(pf.preview_status, "ready")
        self.assertEqual(pf.preview_width, 2000)
        self.assertEqual(pf.preview_height, 1500)
        # Rows drained.
        self.assertFalse(
            self.env["printart.webhook_pending"].sudo().search([("file_id", "=", fid)])
        )

    def test_consume_applies_file_deleted(self):
        fid = str(uuid.uuid4())
        self._pending(fid, "file_deleted",
                      {"event_type": "file_deleted", "file_id": fid, "cause": "nas_missing"})
        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "x.pdf",
            "checksum_sha256": "b" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "gateway_version": "0.1.0",
            "preview_status": "ready",
            "state": "linked",
            "nas_available": True,
        })
        applied = self.env["printart.webhook_pending"].sudo()._consume_for_file(pf)
        self.assertEqual(applied, 1)
        pf.invalidate_recordset()
        self.assertFalse(pf.nas_available)

    def test_consume_skips_other_file_ids(self):
        mine = str(uuid.uuid4())
        other = str(uuid.uuid4())
        self._pending(other, "preview_ready",
                      {"event_type": "preview_ready", "file_id": other,
                       "preview": {"width": 1, "height": 1}})
        pf = self.env["printart.file"].sudo().create({
            "file_id": mine,
            "original_filename": "y.pdf",
            "checksum_sha256": "c" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
        })
        applied = self.env["printart.webhook_pending"].sudo()._consume_for_file(pf)
        self.assertEqual(applied, 0)
        # The other file's pending row is untouched.
        self.assertTrue(
            self.env["printart.webhook_pending"].sudo().search([("file_id", "=", other)])
        )

    def test_duplicate_jti_blocked_by_unique(self):
        fid = str(uuid.uuid4())
        jti = str(uuid.uuid4())
        self._pending(fid, "preview_ready",
                      {"event_type": "preview_ready", "file_id": fid}, jti=jti)
        with self.assertRaises(Exception):
            self._pending(fid, "preview_ready",
                          {"event_type": "preview_ready", "file_id": fid}, jti=jti)

    # ---- Ordering invariants ----------------------------------------------
    # These two tests are the witnesses that _consume_for_file applies events
    # in (occurred_at ASC, id ASC) order. They are constructed so that only the
    # correct sort yields the asserted final state — no ambiguity.

    def test_consume_order_follows_occurred_at_not_id(self):
        """Create the NEWER event first (lower id, later occurred_at) and the
        OLDER event second (higher id, earlier occurred_at). Correct ordering
        must apply the older row first despite its larger id.

        Witness: `preview_ready` sets nas_available=True; `file_deleted` sets it
        False. If applied in correct (occurred_at ASC) order, end state is
        nas_available=False. If the sort accidentally fell back to id order,
        end state would be nas_available=True.
        """
        fid = str(uuid.uuid4())
        pending = self.env["printart.webhook_pending"].sudo()

        base = datetime(2026, 4, 21, 10, 0, 0)
        # Row created FIRST (smaller id) but semantically NEWER.
        pending.create({
            "file_id": fid,
            "event_type": "file_deleted",
            "payload_json": json.dumps({
                "event_type": "file_deleted", "file_id": fid, "cause": "nas_missing",
            }),
            "jti": str(uuid.uuid4()),
            "occurred_at": base + timedelta(seconds=60),  # later
        })
        # Row created SECOND (larger id) but semantically OLDER.
        pending.create({
            "file_id": fid,
            "event_type": "preview_ready",
            "payload_json": json.dumps({
                "event_type": "preview_ready", "file_id": fid,
                "preview": {"width": 1600, "height": 1200},
            }),
            "jti": str(uuid.uuid4()),
            "occurred_at": base,  # earlier
        })

        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "order1.pdf",
            "checksum_sha256": "e" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
            "nas_available": True,
        })
        applied = pending._consume_for_file(pf)
        self.assertEqual(applied, 2)
        pf.invalidate_recordset()
        # Correct order: preview_ready first (nas→True, status→ready),
        # then file_deleted (nas→False).
        self.assertEqual(pf.preview_status, "ready")
        self.assertFalse(
            pf.nas_available,
            "ordering failed: file_deleted was not applied after preview_ready "
            "(sort must use occurred_at, not id, when they disagree)",
        )

    def test_consume_order_tiebreak_by_id(self):
        """Two events with IDENTICAL occurred_at. Correct ordering breaks the
        tie on id ASC (Postgres BIGSERIAL, insertion order within this txn).

        Witness: both rows are `preview_ready` with different dimensions.
        Under (id ASC) tiebreak the second-created row is applied last and its
        dimensions win.
        """
        fid = str(uuid.uuid4())
        pending = self.env["printart.webhook_pending"].sudo()
        t = datetime(2026, 4, 21, 11, 0, 0)

        first = pending.create({
            "file_id": fid,
            "event_type": "preview_ready",
            "payload_json": json.dumps({
                "event_type": "preview_ready", "file_id": fid,
                "preview": {"width": 100, "height": 100},
            }),
            "jti": str(uuid.uuid4()),
            "occurred_at": t,
        })
        second = pending.create({
            "file_id": fid,
            "event_type": "preview_ready",
            "payload_json": json.dumps({
                "event_type": "preview_ready", "file_id": fid,
                "preview": {"width": 2000, "height": 1500},
            }),
            "jti": str(uuid.uuid4()),
            "occurred_at": t,  # identical to first
        })
        # Sanity: the rows actually tie on occurred_at, and second.id > first.id.
        self.assertEqual(first.occurred_at, second.occurred_at)
        self.assertGreater(second.id, first.id)

        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "order2.pdf",
            "checksum_sha256": "f" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
        })
        pending._consume_for_file(pf)
        pf.invalidate_recordset()
        # Applied last wins; second row had (2000, 1500).
        self.assertEqual(pf.preview_width, 2000)
        self.assertEqual(pf.preview_height, 1500)
