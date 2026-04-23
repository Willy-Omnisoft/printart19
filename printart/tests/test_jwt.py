import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt as pyjwt

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.printart.utils import jwt_helper

# A known-good 48-byte secret. Not the production secret.
TEST_SECRET = "test-secret-never-use-in-prod-please-xxxxxxxxxx"


@tagged("post_install", "-at_install")
class TestJwtUtility(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ICP = cls.env["ir.config_parameter"].sudo()
        ICP.set_param("printart.jwt_secret", TEST_SECRET)
        ICP.set_param("printart.jwt_issuer", jwt_helper.ISSUER_ODOO)
        ICP.set_param("printart.jwt_audience", jwt_helper.ISSUER_GATEWAY)
        ICP.set_param("printart.upload_token_ttl", "1800")
        ICP.set_param("printart.download_token_ttl", "300")
        ICP.set_param("printart.webhook_max_clock_skew", "60")

    # ---- Short secret rejected ----
    def test_short_secret_rejected(self):
        self.env["ir.config_parameter"].sudo().set_param("printart.jwt_secret", "too-short")
        with self.assertRaises(jwt_helper.JWTConfigError):
            jwt_helper.mint_upload_token(self.env, user_id=1, so_id=1, sol_id=1)
        # Restore the good secret for other tests in this class.
        self.env["ir.config_parameter"].sudo().set_param("printart.jwt_secret", TEST_SECRET)

    # ---- mint_upload_token: claims are correct ----
    def test_upload_token_claims(self):
        token, ttl = jwt_helper.mint_upload_token(
            self.env, user_id=42, so_id=100, sol_id=200
        )
        self.assertEqual(ttl, 1800)
        claims = pyjwt.decode(
            token, TEST_SECRET,
            algorithms=[jwt_helper.ALGORITHM],
            issuer=jwt_helper.ISSUER_ODOO,
            audience=jwt_helper.ISSUER_GATEWAY,
        )
        self.assertEqual(claims["scope"], jwt_helper.SCOPE_UPLOAD)
        self.assertEqual(claims["sub"], "42")
        self.assertEqual(claims["so_id"], 100)
        self.assertEqual(claims["sol_id"], 200)
        self.assertIn("jti", claims)
        self.assertGreater(claims["exp"], claims["iat"])
        self.assertEqual(claims["exp"] - claims["iat"], 1800)

    # ---- mint_download_token: claims + TTL ----
    def test_download_token_claims(self):
        fid = str(uuid.uuid4())
        token, ttl = jwt_helper.mint_download_token(self.env, user_id=7, file_id=fid)
        self.assertEqual(ttl, 300)
        claims = pyjwt.decode(
            token, TEST_SECRET,
            algorithms=[jwt_helper.ALGORITHM],
            issuer=jwt_helper.ISSUER_ODOO,
            audience=jwt_helper.ISSUER_GATEWAY,
        )
        self.assertEqual(claims["scope"], jwt_helper.SCOPE_DOWNLOAD)
        self.assertEqual(claims["file_id"], fid)
        self.assertEqual(claims["sub"], "7")

    # ---- verify_gateway_token: happy path ----
    def test_verify_gateway_token_ok(self):
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "jti": str(uuid.uuid4()),
                "iss": jwt_helper.ISSUER_GATEWAY,
                "aud": jwt_helper.ISSUER_ODOO,
                "sub": "file-uuid-abc",
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "scope": jwt_helper.SCOPE_PREVIEW_CALLBACK,
                "event": "preview_ready",
            },
            TEST_SECRET,
            algorithm=jwt_helper.ALGORITHM,
        )
        claims = jwt_helper.verify_gateway_token(self.env, token)
        self.assertEqual(claims["event"], "preview_ready")
        self.assertEqual(claims["iss"], jwt_helper.ISSUER_GATEWAY)

    # ---- verify_gateway_token: wrong scope ----
    def test_verify_gateway_token_wrong_scope(self):
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "jti": "x", "iss": jwt_helper.ISSUER_GATEWAY,
                "aud": jwt_helper.ISSUER_ODOO, "sub": "x",
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "scope": "upload",  # not a gateway-issuable scope
            },
            TEST_SECRET, algorithm=jwt_helper.ALGORITHM,
        )
        with self.assertRaises(jwt_helper.JWTValidationError):
            jwt_helper.verify_gateway_token(self.env, token)

    # ---- verify_gateway_token: wrong issuer ----
    def test_verify_gateway_token_wrong_issuer(self):
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "jti": "x", "iss": "somebody-else",
                "aud": jwt_helper.ISSUER_ODOO, "sub": "x",
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "scope": jwt_helper.SCOPE_PREVIEW_CALLBACK,
            },
            TEST_SECRET, algorithm=jwt_helper.ALGORITHM,
        )
        with self.assertRaises(jwt_helper.JWTValidationError):
            jwt_helper.verify_gateway_token(self.env, token)

    # ---- verify_gateway_token: expired ----
    def test_verify_gateway_token_expired(self):
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "jti": "x", "iss": jwt_helper.ISSUER_GATEWAY,
                "aud": jwt_helper.ISSUER_ODOO, "sub": "x",
                "iat": int((now - timedelta(minutes=10)).timestamp()),
                "exp": int((now - timedelta(minutes=5)).timestamp()),  # in the past
                "scope": jwt_helper.SCOPE_PREVIEW_CALLBACK,
            },
            TEST_SECRET, algorithm=jwt_helper.ALGORITHM,
        )
        with self.assertRaises(jwt_helper.JWTValidationError):
            jwt_helper.verify_gateway_token(self.env, token)

    # ---- verify_gateway_token: bad signature ----
    def test_verify_gateway_token_bad_signature(self):
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "jti": "x", "iss": jwt_helper.ISSUER_GATEWAY,
                "aud": jwt_helper.ISSUER_ODOO, "sub": "x",
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=5)).timestamp()),
                "scope": jwt_helper.SCOPE_PREVIEW_CALLBACK,
            },
            "a-different-but-long-enough-secret-xxxxxxxxx",
            algorithm=jwt_helper.ALGORITHM,
        )
        with self.assertRaises(jwt_helper.JWTValidationError):
            jwt_helper.verify_gateway_token(self.env, token)
