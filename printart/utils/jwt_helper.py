"""JWT helpers matching the Printart Gateway contract.

All tokens are HS256. The shared HMAC secret lives in ir.config_parameter under
the key ``printart.jwt_secret`` and must be at least 32 bytes (RFC 7518 §3.2).

Odoo mints tokens for the gateway (scopes: upload, download, preview, admin);
the gateway mints one scope back to Odoo (preview_callback, used on webhooks).
Nothing in this file knows about Odoo's request/response machinery — the
controllers handle that.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt as pyjwt

ALGORITHM = "HS256"
MIN_KEY_BYTES = 32

# Issuer / audience constants. These match the gateway's constants exactly.
ISSUER_ODOO = "odoo"
ISSUER_GATEWAY = "printart-gateway"

# Scopes.
SCOPE_UPLOAD = "upload"
SCOPE_DOWNLOAD = "download"
SCOPE_PREVIEW = "preview"
SCOPE_ADMIN = "admin"
SCOPE_PREVIEW_CALLBACK = "preview_callback"

REQUIRED_CLAIMS = ("exp", "iat", "jti", "sub", "scope")


class JWTConfigError(Exception):
    """Shared secret / issuer / audience is missing or invalid."""


class JWTValidationError(Exception):
    """Token failed verification."""


# ---------------------------------------------------------------------------
# Config readers
# ---------------------------------------------------------------------------

def _cfg(env, key: str, default: Optional[str] = None) -> str:
    val = env["ir.config_parameter"].sudo().get_param(key, default)
    if val in (None, False, ""):
        if default is None:
            raise JWTConfigError(f"missing ir.config_parameter: {key!r}")
        return default
    return str(val)


def _secret(env) -> str:
    s = _cfg(env, "printart.jwt_secret")
    if len(s.encode("utf-8")) < MIN_KEY_BYTES:
        raise JWTConfigError(
            f"printart.jwt_secret must be at least {MIN_KEY_BYTES} bytes "
            f"(RFC 7518 §3.2). Generate one with: openssl rand -hex 32"
        )
    return s


def _issuer(env) -> str:
    return _cfg(env, "printart.jwt_issuer", ISSUER_ODOO)


def _audience(env) -> str:
    return _cfg(env, "printart.jwt_audience", ISSUER_GATEWAY)


def _clock_skew(env) -> int:
    try:
        return int(_cfg(env, "printart.webhook_max_clock_skew", "60"))
    except ValueError as e:
        raise JWTConfigError("printart.webhook_max_clock_skew must be integer") from e


def _upload_ttl(env) -> int:
    return int(_cfg(env, "printart.upload_token_ttl", "1800"))


def _download_ttl(env) -> int:
    return int(_cfg(env, "printart.download_token_ttl", "300"))


# ---------------------------------------------------------------------------
# Sign (Odoo → Gateway)
# ---------------------------------------------------------------------------

def _sign(env, *, scope: str, subject: str, ttl_seconds: int,
          extra_claims: Optional[dict[str, Any]] = None) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "jti": str(uuid.uuid4()),
        "iss": _issuer(env),
        "aud": _audience(env),
        "sub": str(subject),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
        "scope": scope,
    }
    if extra_claims:
        payload.update(extra_claims)
    return pyjwt.encode(payload, _secret(env), algorithm=ALGORITHM)


def mint_upload_token(env, *, user_id: int, so_id: int, sol_id: int,
                      ttl_seconds: Optional[int] = None) -> tuple[str, int]:
    """Return (token, expires_in_seconds)."""
    ttl = ttl_seconds or _upload_ttl(env)
    token = _sign(
        env,
        scope=SCOPE_UPLOAD,
        subject=user_id,
        ttl_seconds=ttl,
        extra_claims={"so_id": int(so_id), "sol_id": int(sol_id)},
    )
    return token, ttl


def mint_download_token(env, *, user_id: int, file_id: str,
                        ttl_seconds: Optional[int] = None) -> tuple[str, int]:
    ttl = ttl_seconds or _download_ttl(env)
    token = _sign(
        env,
        scope=SCOPE_DOWNLOAD,
        subject=user_id,
        ttl_seconds=ttl,
        extra_claims={"file_id": str(file_id)},
    )
    return token, ttl


def mint_preview_token(env, *, user_id: int, ttl_seconds: int = 900) -> str:
    """Server-to-server preview-fetch token for Odoo's own use (Step 5)."""
    return _sign(env, scope=SCOPE_PREVIEW, subject=user_id, ttl_seconds=ttl_seconds)


def mint_admin_token(env, *, user_id: int, ttl_seconds: int = 300) -> str:
    return _sign(env, scope=SCOPE_ADMIN, subject=user_id, ttl_seconds=ttl_seconds)


# ---------------------------------------------------------------------------
# Verify (Gateway → Odoo webhook)
# ---------------------------------------------------------------------------

def verify_gateway_token(env, token: str, *,
                         expected_scope: str = SCOPE_PREVIEW_CALLBACK) -> dict[str, Any]:
    """Validate a gateway-issued token. Returns the decoded claims dict.

    Expected shape:
      iss = "printart-gateway"
      aud = "odoo"                (matches ir.config_parameter printart.jwt_issuer)
      scope = expected_scope
    """
    try:
        payload = pyjwt.decode(
            token,
            _secret(env),
            algorithms=[ALGORITHM],
            issuer=ISSUER_GATEWAY,
            audience=_issuer(env),     # gateway addresses us by our configured issuer
            leeway=_clock_skew(env),
            options={"require": list(REQUIRED_CLAIMS)},
        )
    except pyjwt.PyJWTError as e:
        raise JWTValidationError(str(e)) from e

    got_scope = payload.get("scope")
    if got_scope != expected_scope:
        raise JWTValidationError(
            f"scope mismatch: got {got_scope!r}, expected {expected_scope!r}"
        )
    return payload
