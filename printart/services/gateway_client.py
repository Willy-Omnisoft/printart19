"""Thin HTTP client for the Printart gateway.

Owns the transport concern (URL, headers, timeouts, byte limits) so that the
``printart.file`` model stays focused on state + persistence. No Odoo-specific
dependencies beyond ``ir.config_parameter`` and ``jwt_helper``; easy to mock
in tests by patching ``gateway_client.fetch_preview``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import requests

from odoo.addons.printart.utils import jwt_helper

_logger = logging.getLogger(__name__)

# Matches the gateway's default PRINTART_PREVIEW_MAX_BYTES. Defence-in-depth:
# if the gateway ever misconfigures, Odoo refuses oversize payloads.
PREVIEW_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_TOKEN_TTL_SECONDS = 300

ALLOWED_VARIANTS = ("main", "thumb")


class PreviewFetchError(Exception):
    """Raised on any failure to retrieve preview bytes from the gateway.

    Caught by ``printart.file._fetch_preview_bytes`` and persisted into
    ``preview_fetch_last_error`` so reconciliation can retry later.
    """


@dataclass(frozen=True)
class FetchedPreview:
    content: bytes
    mimetype: str


def _base_url(env) -> str:
    base = (env["ir.config_parameter"].sudo().get_param("printart.gateway_base_url") or "").rstrip("/")
    if not base:
        raise PreviewFetchError("printart.gateway_base_url is not configured")
    return base


def _verify_option(env):
    """Return the value to pass to ``requests.get(verify=...)``.

    Resolution order (first match wins):
      1. ``printart.gateway_ca_bundle`` — path to a CA bundle file that
         the operator has copied onto the Odoo host. This is the *proper*
         fix for LAN-first deployments using Caddy's internal CA.
      2. ``printart.gateway_verify_ssl`` — set to "False" to disable TLS
         verification entirely. **LAN-only**; must be removed or set back
         to True when the gateway switches to a publicly-trusted cert.
      3. Default: True (verify against certifi's bundle).
    """
    ICP = env["ir.config_parameter"].sudo()

    ca_bundle = (ICP.get_param("printart.gateway_ca_bundle") or "").strip()
    if ca_bundle:
        return ca_bundle

    verify_raw = (ICP.get_param("printart.gateway_verify_ssl", "True") or "True").strip().lower()
    if verify_raw in ("false", "0", "no", "off"):
        _logger.warning(
            "printart.gateway_verify_ssl is off — TLS verification disabled on "
            "Odoo → gateway calls. Acceptable for LAN-only deployments; switch "
            "back to True (or remove the param) before going public."
        )
        return False
    return True


def fetch_preview(
    env,
    file_id: str,
    *,
    variant: str = "main",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> FetchedPreview:
    """Fetch preview bytes for one variant. Raises ``PreviewFetchError`` on any failure."""
    if variant not in ALLOWED_VARIANTS:
        raise PreviewFetchError(f"unknown variant: {variant!r}")

    base = _base_url(env)
    url = f"{base}/api/v1/files/{file_id}/preview"
    params = {"variant": variant} if variant != "main" else {}

    try:
        token = jwt_helper.mint_preview_token(
            env, user_id=env.user.id, ttl_seconds=DEFAULT_TOKEN_TTL_SECONDS,
        )
    except jwt_helper.JWTConfigError as e:
        raise PreviewFetchError(f"config error: {e}") from e

    try:
        r = requests.get(
            url,
            params=params,
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
            stream=False,
            verify=_verify_option(env),
        )
    except requests.RequestException as e:
        raise PreviewFetchError(f"gateway unreachable: {e}") from e

    if r.status_code == 404:
        raise PreviewFetchError(f"preview not ready on gateway (variant={variant})")
    if r.status_code == 410:
        raise PreviewFetchError(f"preview missing on gateway storage (variant={variant})")
    if r.status_code != 200:
        detail = (r.text or "")[:256]
        raise PreviewFetchError(f"gateway returned HTTP {r.status_code}: {detail}")

    content = r.content
    if len(content) > PREVIEW_MAX_BYTES:
        raise PreviewFetchError(
            f"preview too large: {len(content)} > {PREVIEW_MAX_BYTES} bytes"
        )
    mimetype = r.headers.get("Content-Type", "image/webp").split(";", 1)[0].strip()
    return FetchedPreview(content=content, mimetype=mimetype)
