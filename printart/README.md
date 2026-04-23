# Printart — Gateway Integration (Odoo 19)

Server-side foundation (Steps 1–4) for integrating the Printart local file gateway.

## What's in this module

- **`printart.file`** model with the fields from the integration contract (identity, preview state, availability, linkage, provenance). Inherits `mail.thread` for chatter.
- **Three security groups** (upload / production / admin) with implied-chain inheritance.
- **`ir.config_parameter`** defaults and admin-editable overrides for gateway URL, JWT issuer/audience, token TTLs, and webhook clock-skew.
- **JWT helper** (`printart.utils.jwt_helper`) — HS256 mint + verify matching the gateway contract, enforcing a ≥ 32-byte secret (RFC 7518 §3.2).
- **Four HTTP controllers:**
  - `POST /printart/sol/<sol_id>/upload-token` — session-authed JSON-RPC, group check, returns short-lived upload JWT.
  - `POST /printart/file/<file_id>/download-token` — session-authed JSON-RPC, production-group check, returns short-lived single-use download JWT.
  - `POST /printart/sol/<sol_id>/link-file` — session-authed JSON-RPC, creates/idempotently returns a `printart.file` record after the gateway finalized an upload.
  - `POST /printart/gateway/webhook` — public endpoint, authenticated via gateway-issued `preview_callback` JWT, applies preview-lifecycle events idempotently.

## Not in this module yet (Phase 1, later steps)

- Preview **bytes** fetch from the gateway (Step 5 — `queue.job` to GET `/api/v1/files/<id>/preview`, attach as `ir.attachment`).
- `sale.order.line` UI (upload widget, preview display, conditional download button — Step 6).
- Admin UI actions (regenerate / reassign / delete — Step 7).
- Reconciliation cron (Step 8).
- Record rules beyond ACL (Step 10 hardening).

## Dependencies

- Odoo 19 (`depends` on `base`, `sale`, `mail`).
- `PyJWT >= 2.9`. Installed on Odoo.sh via the repository-root `requirements.txt`; locally via `pip install PyJWT`.

## Install / update

```bash
cd /Users/wil.ai/Developer/odoo-19.0

# First install
./odoo-bin -d printart_dev \
  --addons-path=addons,../printart19 \
  -i printart \
  --dev=xml,reload,qweb

# Later, update code changes
./odoo-bin -d printart_dev \
  --addons-path=addons,../printart19 \
  -u printart \
  --dev=xml,reload,qweb
```

After install, set the shared secret (same value as the gateway):

1. In Odoo, enable developer mode.
2. Settings → Technical → Parameters → System Parameters.
3. Create `printart.jwt_secret` with a ≥ 32-byte value (e.g. `openssl rand -hex 32`).
4. (Optional) Adjust `printart.gateway_base_url` to your gateway's address.

## Manual end-to-end test without a UI

Because the browser widget is not built yet, use the JSON-RPC endpoints directly via curl:

```bash
# 1. Log in as a user who is in the Upload group. Use Odoo's /web/session/authenticate
#    to get a session cookie; store it in cookies.txt.

curl -s -c cookies.txt -H "Content-Type: application/json" \
  -d '{"params":{"db":"printart_dev","login":"admin","password":"admin"}}' \
  http://localhost:8069/web/session/authenticate

# 2. Mint an upload token for SOL #<N>
curl -s -b cookies.txt -H "Content-Type: application/json" \
  -d '{"params":{}}' \
  http://localhost:8069/printart/sol/<N>/upload-token | jq .

# 3. Drive the upload against the gateway using the token you got back.
#    See printart-gateway/docs/TESTING.md for the curl flow; end at `finalize`.

# 4. Link the file in Odoo (after `finalize` returns file_id + metadata):
curl -s -b cookies.txt -H "Content-Type: application/json" \
  -d '{"params":{
        "file_id":"<UUID FROM FINALIZE>",
        "checksum_sha256":"<SHA256>",
        "size_bytes": 12345,
        "original_filename":"sample.pdf",
        "mime_type":"application/pdf"
      }}' \
  http://localhost:8069/printart/sol/<N>/link-file | jq .

# 5. Watch the webhook fire when the gateway worker finishes. Check:
#    - Odoo logs for "printart.webhook applied event=preview_ready ..."
#    - The printart.file record in Settings → Technical → Database Structure
#      (or wait for the list view in Step 6).
#    - Chatter on the record for "Gateway webhook: preview ready (WxH)."
```

## Running tests

```bash
./odoo-bin -d printart_test \
  --addons-path=addons,../printart19 \
  -i printart --test-enable --stop-after-init \
  --test-tags '/printart'
```

Covers JWT roundtrip + claims shape + negatives, and webhook auth + semantic idempotency.

## Manual UI test script (Step 6)

Prerequisites: gateway + worker + Postgres + Redis running (see
`printart-gateway/docs/TESTING.md`), shared `printart.jwt_secret` configured
identically on both sides, and `printart.gateway_base_url` pointing at your
running gateway (e.g., `http://localhost:8080`).

1. **Install / upgrade and restart** (assets must recompile):
   ```bash
   ./odoo-bin -d printart_dev --addons-path=addons,../printart19 \
     -u printart --dev=xml,reload,qweb
   ```
   Then hard-reload the browser (`Shift+Ctrl+R`) so the new OWL widgets are picked up.

2. **Assign groups** in Settings → Users:
   * A "Sales user" with **Printart / Upload**.
   * A "Production user" with **Printart / Production (download originals)**.
   * Yourself with **Printart / Admin** for access to the Files menu.

3. **Upload from a Sales Order** (as the Upload user):
   * Open any sales order, expand an order line (pencil icon / caret).
   * A *Production files* notebook page appears. Click **Upload production file**.
   * Pick any JPEG/PNG/WebP/TIFF/PDF. Watch the progress bar — the dialog drives
     token → init → TUS chunks → finalize → link-file.
   * On success the dialog closes and the file appears in the One2many list
     with `preview_status=pending` and `preview_available_in_odoo=False`.

4. **Wait for the preview** (seconds):
   * The gateway worker renders; the webhook fires; Odoo pulls bytes.
   * Refresh the line (or the form re-syncs after a save). `preview_status`
     flips to `ready`, `preview_available_in_odoo` becomes True, the thumbnail
     appears in the One2many list. Open the file's form view to see the full
     preview.

5. **Smart button**:
   * Go back to the SO header. The smart button shows the file count; click it
     to land in a filtered `printart.file` list scoped to this SO.

6. **Download original — happy path** (as Production user):
   * Open the file's form. The **Download original** button is visible.
   * Click it. Browser saves `original_filename` via an authenticated fetch;
     the token never appears in the URL bar, network log, or history.

7. **Download denied — cosmetic and server-side**:
   * Log in as the Upload-only user (no Production group). The button is
     hidden on the form.
   * As the Production user, set `nas_available=False` from the
     Admin UI or via shell: the button hides itself; if invoked (e.g. via
     developer console), `action_download_original` raises `UserError`.
   * As the Production user with the button visible but the browser is
     off-LAN: the gateway's Caddy allowlist + app CIDR check return 403 —
     no bytes ever transit.

8. **Failure / recovery states** visible in the UI:
   * **Preview failed/unsupported**: upload an AI or PSD file. The form shows
     a yellow "Preview generation failed" alert with the reason.
   * **NAS missing**: force `nas_available=False` on a file. The "Download"
     button disappears and a red banner appears on the form.
   * **Preview bytes deferred**: stop Odoo's egress to the gateway (bad DNS),
     trigger a `preview_ready` webhook. Record shows `preview_status=ready`
     but `preview_available_in_odoo=False`; the form displays the blue
     "Preview is being prepared…" alert with the last fetch error appended.
     Restore connectivity and run from Odoo shell:
     ```python
     env["printart.file"]._reconcile_missing_preview_bytes()
     ```
     Alert clears; thumbnail renders.

## Known limitations (intentionally deferred)

- **No resume across page reload.** TUS session is abandoned if the browser
  tab closes mid-upload; user restarts. Full `tus-js-client` wiring is Step 7+.
- **No drag-and-drop, no multi-file, no role labels, no reorder.**
- **No bulk regenerate / reassign / delete UI.** Admin actions live on the
  `printart.file` form (regenerate/reassign/delete arrive in Step 7).
- **No cron** — `_reconcile_missing_preview_bytes` must be invoked manually;
  Step 8 adds the `ir.cron`.
- **No customer portal.** Out of Phase-1 scope entirely.

## Contract guarantees (v19.0.1.4.0)

- **`size_bytes`** is stored as Postgres `int8` via a local `BigInteger(fields.Integer)` subclass. Round-trips as plain Python `int`. Covers files up to ~9.2 EB.
- **Webhook `event_type`** is required in *both* the signed JWT (claim `event`) and the HTTP body (field `event_type`). A mismatch or a missing body field is rejected with HTTP 400 — fails closed. The gateway was adjusted to mirror `event_type` into the body (`services/webhooks.py::enqueue`).
- **Webhook arriving before `link-file`** is buffered in `printart.webhook_pending` and acknowledged with HTTP 202. When the matching `printart.file` is created, `link-file` drains the buffer and applies events in order. Duplicate deliveries of the same `jti` are blocked by a UNIQUE constraint.
- **Preview bytes** are fetched into Odoo as `ir.attachment` synchronously inside `_apply_preview_ready` via `services/gateway_client.py`. The fetch is **idempotent** (no-op when both main + thumb attachments exist) and **best-effort** (gateway errors are captured in `preview_fetch_last_error`; `preview_status` stays `ready`, and `_reconcile_missing_preview_bytes` retries later). The gateway's `GET /api/v1/files/{id}/preview` now accepts `?variant=main|thumb` (defaults to `main`).
- **Two-axis preview readiness.** `preview_status` is the *gateway-side* render state (`pending → processing → ready | failed | unsupported`); `preview_attachment_id` is the *Odoo-side* bytes-cached signal. They can legitimately disagree during the window between webhook arrival and successful bytes fetch. The composite stored computed field **`preview_available_in_odoo`** is True only when both axes agree on ready.

## UI rule for Step 6 and beyond

**Any view element that decides "show preview vs. placeholder" MUST bind to `preview_available_in_odoo`.** Do not gate UI on `preview_status == "ready"` alone — that signal does not know whether Odoo holds the bytes yet, and off-site users reading from Odoo.sh cannot reach the gateway to fall back to a live fetch.

Correct patterns:

```xml
<!-- detail / form view -->
<field name="preview_attachment_id" widget="image" invisible="not preview_available_in_odoo"/>
<div invisible="preview_available_in_odoo">
    <span>Preview is being prepared…</span>
</div>

<!-- tree / list filter -->
<filter name="preview_pending" string="Preview not yet fetched"
        domain="[('preview_status','=','ready'),
                ('preview_available_in_odoo','=',False)]"/>
```

`preview_available_in_odoo` is stored and indexed, so it is usable in domains, filters, search-view defaults, and record rules.

## Known gaps flagged for follow-up

- No stable `event_id` in webhook payloads → idempotency is *semantic* (same final state, no duplicate chatter) rather than keyed on an event UUID. Phase 2 can add `event_id` to the payload for stricter per-delivery tracking.
- Stale `printart.webhook_pending` rows (browser closed between gateway `finalize` and `link-file`) have no automatic expiry yet; Step 8's reconciliation cron should age them out.
- `_reconcile_missing_preview_bytes` exists and works, but has no `ir.cron` entry yet — call it manually or add the cron in Step 8.
