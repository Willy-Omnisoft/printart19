import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt as pyjwt

from odoo.tests.common import HttpCase, tagged

from odoo.addons.printart.services import gateway_client
from odoo.addons.printart.services.gateway_client import FetchedPreview
from odoo.addons.printart.utils import jwt_helper

TEST_SECRET = "test-secret-never-use-in-prod-please-xxxxxxxxxx"


def _sign_gateway(secret: str, *, event: str = "preview_ready", file_id: str | None = None,
                  issuer: str = jwt_helper.ISSUER_GATEWAY,
                  audience: str = jwt_helper.ISSUER_ODOO,
                  scope: str = jwt_helper.SCOPE_PREVIEW_CALLBACK,
                  ttl_seconds: int = 300) -> str:
    now = datetime.now(timezone.utc)
    return pyjwt.encode(
        {
            "jti": str(uuid.uuid4()),
            "iss": issuer,
            "aud": audience,
            "sub": file_id or "gateway",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
            "scope": scope,
            "event": event,
        },
        secret, algorithm=jwt_helper.ALGORITHM,
    )


@tagged("post_install", "-at_install")
class TestWebhook(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ICP = cls.env["ir.config_parameter"].sudo()
        ICP.set_param("printart.jwt_secret", TEST_SECRET)
        ICP.set_param("printart.jwt_issuer", jwt_helper.ISSUER_ODOO)
        ICP.set_param("printart.jwt_audience", jwt_helper.ISSUER_GATEWAY)
        ICP.set_param("printart.webhook_max_clock_skew", "60")
        ICP.set_param("printart.gateway_base_url", "http://gateway.test")

        # Step 5: the webhook now triggers a preview-bytes fetch as part of
        # _apply_preview_ready. Patch the transport so these tests remain
        # hermetic — dedicated fetch tests live in test_preview_fetch.py.
        cls._fetch_patcher = patch.object(
            gateway_client, "fetch_preview",
            return_value=FetchedPreview(content=b"fake-preview", mimetype="image/webp"),
        )
        cls._fetch_patcher.start()
        cls.addClassCleanup(cls._fetch_patcher.stop)

        cls.file_id = str(uuid.uuid4())
        cls.pf = cls.env["printart.file"].sudo().create({
            "file_id": cls.file_id,
            "original_filename": "sample.pdf",
            "checksum_sha256": "a" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 123456,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
            "nas_available": True,
        })

    def _post(self, *, body: dict, auth_header: str | None) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if auth_header is not None:
            headers["Authorization"] = auth_header
        r = self.url_open(
            "/printart/gateway/webhook",
            data=json.dumps(body).encode(),
            headers=headers,
            timeout=10,
        )
        try:
            payload = r.json()
        except ValueError:
            payload = {"_raw": r.text}
        return r.status_code, payload

    # ---- 401 / 400 auth & payload surface --------------------------------
    def test_rejects_missing_auth(self):
        status, _ = self._post(
            body={"event_type": "preview_ready", "file_id": self.file_id}, auth_header=None,
        )
        self.assertEqual(status, 401)

    def test_rejects_bad_signature(self):
        token = _sign_gateway("some-OTHER-secret-long-enough-to-pass-32-bytes",
                              file_id=self.file_id)
        status, _ = self._post(
            body={"event_type": "preview_ready", "file_id": self.file_id,
                  "preview": {"width": 10, "height": 10}},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 401)

    def test_rejects_wrong_issuer(self):
        token = _sign_gateway(TEST_SECRET, file_id=self.file_id, issuer="not-the-gateway")
        status, _ = self._post(
            body={"event_type": "preview_ready", "file_id": self.file_id},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 401)

    def test_rejects_unknown_event(self):
        token = _sign_gateway(TEST_SECRET, event="something_else", file_id=self.file_id)
        status, body = self._post(
            body={"event_type": "something_else", "file_id": self.file_id},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "unknown event_type")

    # ---- 400 body/JWT event_type mismatch --------------------------------
    def test_rejects_missing_body_event_type(self):
        token = _sign_gateway(TEST_SECRET, event="preview_ready", file_id=self.file_id)
        status, body = self._post(
            body={"file_id": self.file_id, "preview": {"width": 1, "height": 1}},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "missing event_type in body")

    def test_rejects_event_type_mismatch(self):
        token = _sign_gateway(TEST_SECRET, event="preview_ready", file_id=self.file_id)
        status, body = self._post(
            body={"event_type": "preview_failed",  # mismatches the token's `event` claim
                  "file_id": self.file_id, "reason": "oops"},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "event_type mismatch between body and token")
        self.assertEqual(body.get("body_event"), "preview_failed")
        self.assertEqual(body.get("token_event"), "preview_ready")

    # ---- 202 buffered when file not yet linked ---------------------------
    def test_buffers_when_file_not_linked(self):
        ghost = str(uuid.uuid4())
        token = _sign_gateway(TEST_SECRET, file_id=ghost)
        status, body = self._post(
            body={"event_type": "preview_ready", "file_id": ghost,
                  "preview": {"width": 1, "height": 1}},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 202)
        self.assertTrue(body.get("accepted"))
        self.assertTrue(body.get("buffered"))
        self.assertEqual(body.get("reason"), "file_not_yet_linked")

        buffered = self.env["printart.webhook_pending"].sudo().search(
            [("file_id", "=", ghost)]
        )
        self.assertEqual(len(buffered), 1)
        self.assertEqual(buffered.event_type, "preview_ready")

    # ---- 200 apply + semantic idempotency --------------------------------
    def test_preview_ready_applies(self):
        token = _sign_gateway(TEST_SECRET, event="preview_ready", file_id=self.file_id)
        status, body = self._post(
            body={
                "event_type": "preview_ready",
                "file_id": self.file_id,
                "so_id": 0, "sol_id": 0,
                "preview": {"width": 1600, "height": 1200, "size_bytes": 200000, "format": "webp"},
                "thumb": {"width": 320, "height": 240, "size_bytes": 20000, "format": "webp"},
            },
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("accepted"))
        self.assertFalse(body.get("buffered"))

        self.pf.invalidate_recordset()
        self.assertEqual(self.pf.preview_status, "ready")
        self.assertEqual(self.pf.preview_width, 1600)
        self.assertEqual(self.pf.preview_height, 1200)

        msgs_before = self.env["mail.message"].search_count(
            [("res_id", "=", self.pf.id), ("model", "=", "printart.file")]
        )
        token2 = _sign_gateway(TEST_SECRET, event="preview_ready", file_id=self.file_id)
        status2, _ = self._post(
            body={
                "event_type": "preview_ready",
                "file_id": self.file_id,
                "preview": {"width": 1600, "height": 1200, "size_bytes": 200000, "format": "webp"},
                "thumb": {"width": 320, "height": 240, "size_bytes": 20000, "format": "webp"},
            },
            auth_header=f"Bearer {token2}",
        )
        self.assertEqual(status2, 200)
        msgs_after = self.env["mail.message"].search_count(
            [("res_id", "=", self.pf.id), ("model", "=", "printart.file")]
        )
        self.assertEqual(
            msgs_before, msgs_after,
            "second identical webhook must not add a chatter entry (idempotency)",
        )

    def test_preview_failed(self):
        fid = str(uuid.uuid4())
        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "broken.ai",
            "checksum_sha256": "b" * 64,
            "mime_type": "application/illustrator",
            "size_bytes": 9999,
            "gateway_version": "0.1.0",
            "preview_status": "processing",
            "state": "linked",
        })
        token = _sign_gateway(TEST_SECRET, event="preview_failed", file_id=fid)
        status, _ = self._post(
            body={"event_type": "preview_failed", "file_id": fid,
                  "reason": "unsupported", "detail": "AI not supported"},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 200)
        pf.invalidate_recordset()
        self.assertEqual(pf.preview_status, "unsupported")
        self.assertIn("AI not supported", pf.preview_error_message or "")

    def test_file_deleted(self):
        fid = str(uuid.uuid4())
        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "gone.pdf",
            "checksum_sha256": "c" * 64,
            "mime_type": "application/pdf",
            "size_bytes": 4321,
            "gateway_version": "0.1.0",
            "preview_status": "ready",
            "state": "linked",
            "nas_available": True,
        })
        token = _sign_gateway(TEST_SECRET, event="file_deleted", file_id=fid)
        status, _ = self._post(
            body={"event_type": "file_deleted", "file_id": fid,
                  "cause": "nas_missing", "note": "disk swap"},
            auth_header=f"Bearer {token}",
        )
        self.assertEqual(status, 200)
        pf.invalidate_recordset()
        self.assertFalse(pf.nas_available)

    # ---- size_bytes now stored as int8 -----------------------------------
    def test_size_bytes_large_value_roundtrip(self):
        fid = str(uuid.uuid4())
        big = 6_442_450_944  # 6 GiB — would overflow int4 silently
        pf = self.env["printart.file"].sudo().create({
            "file_id": fid,
            "original_filename": "banner.tif",
            "checksum_sha256": "d" * 64,
            "mime_type": "image/tiff",
            "size_bytes": big,
            "gateway_version": "0.1.0",
            "preview_status": "pending",
            "state": "linked",
        })
        pf.invalidate_recordset()
        self.assertEqual(pf.size_bytes, big)
        self.assertIsInstance(pf.size_bytes, int)
