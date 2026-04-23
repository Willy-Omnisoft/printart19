/** @odoo-module **/

import { Component } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

/**
 * <widget name="printart_download_button"/>
 *
 * Renders on the printart.file form. Calls the server method
 * printart.file.action_download_original which re-enforces the production
 * group and availability checks; on success, receives a short-lived JWT +
 * gateway URL and fetches bytes with the Authorization header (never via
 * URL query, so the token never lands in logs).
 */
export class PrintartDownloadButton extends Component {
    static template = "printart.DownloadButton";
    static props = { "*": true };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
    }

    get record() {
        return this.props.record;
    }

    get canShow() {
        // Final server-side check still happens in action_download_original.
        // These are cosmetic gates for snappier UX.
        const r = this.record;
        if (!r) return false;
        return (
            r.data?.state === "linked" &&
            r.data?.nas_available === true
        );
    }

    async onClick() {
        try {
            const resId = this.record?.resId;
            if (!resId) return;
            const clientAction = await this.orm.call(
                "printart.file",
                "action_download_original",
                [[resId]],
            );
            await this.action.doAction(clientAction);
        } catch (e) {
            const msg = e?.data?.message || e?.message || String(e);
            this.notification.add(_t("Download failed: %s", msg), {
                type: "danger",
            });
        }
    }
}

registry.category("view_widgets").add("printart_download_button", {
    component: PrintartDownloadButton,
    // Declare the fields we read via record.data so the form loads them even
    // if a future parent view omits explicit <field name="..."/> entries.
    fieldDependencies: [
        { name: "state", type: "selection" },
        { name: "nas_available", type: "boolean" },
    ],
});

/**
 * Client action triggered by printart.file.action_download_original.
 * Runs the authenticated fetch and saves the blob. Token stays in memory
 * for ~5 minutes max and is never logged or put in a URL.
 */
registry.category("actions").add("printart_download_action", async (env, action) => {
    const { token, url, filename } = action.params || {};
    if (!token || !url) {
        env.services.notification.add(_t("Missing download parameters."), { type: "danger" });
        return;
    }
    try {
        const r = await fetch(url, {
            method: "GET",
            headers: { "Authorization": `Bearer ${token}` },
        });
        if (!r.ok) {
            const body = (await r.text().catch(() => "")).slice(0, 256);
            throw new Error(`HTTP ${r.status}${body ? ` — ${body}` : ""}`);
        }
        const blob = await r.blob();
        const objectUrl = URL.createObjectURL(blob);
        try {
            const a = document.createElement("a");
            a.href = objectUrl;
            a.download = filename || "download.bin";
            document.body.appendChild(a);
            a.click();
            a.remove();
        } finally {
            // Let the browser start the save, then release.
            setTimeout(() => URL.revokeObjectURL(objectUrl), 60 * 1000);
        }
        env.services.notification.add(_t("Download started."), { type: "success" });
    } catch (e) {
        env.services.notification.add(
            _t("Download failed: %s", e?.message || String(e)),
            { type: "danger" }
        );
    }
});
