import json
import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class PrintartWebhookPending(models.Model):
    """Buffered gateway webhook event awaiting a matching printart.file.

    Rationale: a gateway webhook can arrive before the browser's `link-file` call
    has created the corresponding ``printart.file`` row (race on fast previews, or
    brief Odoo unavailability). Instead of 404ing and burning the gateway's retry
    budget, we persist the event here and drain the queue inside the link-file
    controller as soon as the matching row exists.

    Rows are deleted on successful consumption. An admin-visible stale row
    indicates either a lost browser link-file call (rare) or a ghost file_id
    (gateway bug) — both are cases a human should look at.
    """
    _name = "printart.webhook_pending"
    _description = "Buffered gateway webhook awaiting matching printart.file"
    _order = "occurred_at asc, id asc"

    file_id = fields.Char(required=True, index=True, help="Gateway UUID this event is about.")
    event_type = fields.Char(required=True, index=True)
    payload_json = fields.Text(required=True, help="Full webhook body (as received).")
    jti = fields.Char(required=True, index=True, help="JWT identifier of the delivery that brought this event.")
    request_id = fields.Char()
    occurred_at = fields.Datetime(
        default=fields.Datetime.now, required=True,
        help="When this event was buffered (not the gateway's render time).",
    )

    # Odoo 19: _sql_constraints is removed; use models.Constraint.
    # jti is unique per delivery; prevents re-buffering the same retry.
    _jti_unique = models.Constraint(
        "UNIQUE(jti)",
        "Webhook with this jti has already been buffered.",
    )

    # ------------------------------------------------------------------
    # Consumption
    # ------------------------------------------------------------------
    def _consume_for_file(self, pf):
        """Apply all pending events for a given printart.file, oldest first.

        Ordering guarantee (see tests/test_webhook_pending.py):

            Primary:   ``occurred_at ASC``  — when the row was buffered by Odoo.
            Tiebreak:  ``id ASC``           — BIGSERIAL, monotonic within a
                                              session, near-monotonic across
                                              concurrent writers.

        ``fields.Datetime`` truncates to second precision, so sub-second arrivals
        tie on ``occurred_at``; the ``id`` tiebreak is load-bearing and must not
        be dropped. The explicit ``order=`` on the search guards against future
        edits to the model-level ``_order``.

        Called by the link-file controller after create(). Safe under concurrency:
        rows are locked via the ORM's default FOR UPDATE on write/unlink, and the
        appliers on ``printart.file`` are themselves idempotent.
        """
        self = self.sudo()
        pending = self.search([("file_id", "=", pf.file_id)], order="occurred_at asc, id asc")
        if not pending:
            return 0

        applied = 0
        for row in pending:
            try:
                payload = json.loads(row.payload_json or "{}")
            except json.JSONDecodeError:
                _logger.warning(
                    "printart.webhook_pending: malformed payload for file_id=%s jti=%s; discarding",
                    row.file_id, row.jti,
                )
                row.unlink()
                continue

            if row.event_type == "preview_ready":
                pf._apply_preview_ready(payload)
            elif row.event_type == "preview_failed":
                pf._apply_preview_failed(payload)
            elif row.event_type == "file_deleted":
                pf._apply_file_deleted(payload)
            else:
                _logger.warning(
                    "printart.webhook_pending: unknown event_type %r for file_id=%s",
                    row.event_type, row.file_id,
                )
                row.unlink()
                continue
            applied += 1
            row.unlink()

        if applied:
            pf.message_post(
                body=_("Applied %s buffered webhook event(s) received before the file was linked.")
                % applied
            )
        return applied
