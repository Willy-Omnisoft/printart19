/** @odoo-module **/

import { Component } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { PrintartUploadDialog } from "./printart_upload_dialog";

/**
 * <widget name="printart_upload_button"/>
 *
 * Renders an "Upload production file" button on the sale.order.line nested
 * form. Disabled until the line has been saved (resId needed to mint the
 * upload JWT). Clicking opens the PrintartUploadDialog, which runs the
 * token → init → TUS PATCH → finalize → link-file flow.
 */
export class PrintartUploadButton extends Component {
    static template = "printart.UploadButton";
    static props = { "*": true };

    setup() {
        this.dialog = useService("dialog");
        this.notification = useService("notification");
    }

    get solId() {
        return this.props.record?.resId || 0;
    }

    get disabled() {
        return !this.solId;
    }

    async onClick() {
        if (!this.solId) {
            this.notification.add(
                _t("Please save the order line before uploading."),
                { type: "warning" }
            );
            return;
        }
        this.dialog.add(PrintartUploadDialog, {
            solId: this.solId,
            // Reload the parent record so the new printart.file appears in the
            // nested list without a full page reload. record.load() is the
            // Odoo 19 idiom; no further notify() call is needed.
            onSuccess: async () => {
                if (this.props.record?.load) {
                    await this.props.record.load();
                }
            },
        });
    }
}

registry.category("view_widgets").add("printart_upload_button", {
    component: PrintartUploadButton,
});

/**
 * Client action handler for the tag returned by
 * ``sale.order.line.action_printart_upload``. Lets Odoo shell / automated
 * actions / future buttons invoke the upload flow through the normal server
 * policy gate and still get the browser-side dialog.
 *
 * Function-style client action: opens the dialog as a side-effect and returns
 * an act_window_close so the action pipeline does not hang.
 */
registry.category("actions").add("printart_open_upload_dialog", (env, action) => {
    const solId = action.params?.sol_id;
    if (!solId) {
        env.services.notification.add(
            _t("Cannot open upload dialog: missing sol_id."),
            { type: "danger" }
        );
        return { type: "ir.actions.act_window_close" };
    }
    env.services.dialog.add(PrintartUploadDialog, { solId });
    return { type: "ir.actions.act_window_close" };
});
