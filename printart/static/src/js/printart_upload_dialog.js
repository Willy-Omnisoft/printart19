/** @odoo-module **/

import { Component, useRef, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { rpc } from "@web/core/network/rpc";

const CHUNK_SIZE = 8 * 1024 * 1024; // 8 MiB per TUS PATCH
const ALLOWED_MIMES_FALLBACK = [
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/tiff",
    "application/pdf",
];

/**
 * Step-through dialog:
 *   idle → picking → uploading → finalizing → linking → done
 *                                                   ↘ error
 *
 * No resumability across refresh (deferred to Step 7+). Individual chunk
 * failures within one session fail the whole session — user restarts.
 */
export class PrintartUploadDialog extends Component {
    static template = "printart.UploadDialog";
    static components = { Dialog };
    static props = {
        solId: { type: Number },
        onSuccess: { type: Function, optional: true },
        close: { type: Function, optional: true },
    };

    setup() {
        this.notification = useService("notification");
        this.state = useState({
            phase: "idle",       // idle | uploading | finalizing | linking | done | error
            progress: 0,
            bytesSent: 0,
            bytesTotal: 0,
            error: "",
            allowedMimes: ALLOWED_MIMES_FALLBACK,
        });
        this.fileInput = useRef("fileInput");
    }

    // ------------------------------------------------------------------
    // View helpers
    // ------------------------------------------------------------------
    get title() {
        return _t("Upload production file");
    }
    get acceptAttr() {
        return (this.state.allowedMimes || []).join(",");
    }
    get percent() {
        return this.state.bytesTotal > 0
            ? Math.floor((this.state.bytesSent / this.state.bytesTotal) * 100)
            : 0;
    }
    get phaseLabel() {
        return {
            idle: _t("Select a file to upload."),
            uploading: _t("Uploading bytes to the gateway…"),
            finalizing: _t("Finalizing upload on the gateway…"),
            linking: _t("Registering the file in Odoo…"),
            done: _t("Done."),
            error: _t("Upload failed."),
        }[this.state.phase] || this.state.phase;
    }

    openFilePicker() {
        this.fileInput.el?.click();
    }

    // ------------------------------------------------------------------
    // The upload flow
    // ------------------------------------------------------------------
    async onFileSelected(ev) {
        const file = ev.target?.files?.[0];
        if (!file) return;

        try {
            // 1. Mint the upload token through Odoo.
            const tokenResp = await rpc(`/printart/sol/${this.props.solId}/upload-token`);
            if (tokenResp.allowed_mimes) {
                this.state.allowedMimes = tokenResp.allowed_mimes;
            }
            if (tokenResp.allowed_mimes && !tokenResp.allowed_mimes.includes(file.type)) {
                throw new Error(
                    _t("File type %s is not allowed.", file.type || "(unknown)")
                );
            }

            // 2. Create the gateway upload session.
            this.state.phase = "uploading";
            this.state.bytesTotal = file.size;
            const initR = await fetch(tokenResp.upload_url_base, {
                method: "POST",
                headers: {
                    "Authorization": `Bearer ${tokenResp.token}`,
                    "Content-Type": "application/json",
                },
                body: JSON.stringify({
                    filename: file.name,
                    mime_type: file.type || "application/octet-stream",
                    size_bytes: file.size,
                }),
            });
            if (!initR.ok) {
                throw new Error(await describeHttpError(initR, "init"));
            }
            const initData = await initR.json();
            const sessionUrl = this._absoluteUrl(tokenResp.upload_url_base, initData.upload_url);

            // 3. Chunked PATCH loop. One session, no resume across reload.
            let offset = 0;
            while (offset < file.size) {
                const end = Math.min(offset + CHUNK_SIZE, file.size);
                const chunk = file.slice(offset, end);
                const patchR = await fetch(sessionUrl, {
                    method: "PATCH",
                    headers: {
                        "Authorization": `Bearer ${tokenResp.token}`,
                        "Content-Type": "application/offset+octet-stream",
                        "Upload-Offset": String(offset),
                    },
                    body: chunk,
                });
                if (!patchR.ok) {
                    throw new Error(await describeHttpError(patchR, `chunk at offset ${offset}`));
                }
                offset = end;
                this.state.bytesSent = offset;
            }

            // 4. Finalize.
            this.state.phase = "finalizing";
            const finR = await fetch(`${sessionUrl}/finalize`, {
                method: "POST",
                headers: { "Authorization": `Bearer ${tokenResp.token}` },
            });
            if (!finR.ok) {
                throw new Error(await describeHttpError(finR, "finalize"));
            }
            const finData = await finR.json();

            // 5. Link in Odoo — creates the printart.file record and drains
            //    any buffered webhooks for this file_id.
            this.state.phase = "linking";
            await rpc(`/printart/sol/${this.props.solId}/link-file`, {
                file_id: finData.file_id,
                checksum_sha256: finData.checksum_sha256,
                size_bytes: finData.size_bytes,
                original_filename: finData.original_filename,
                mime_type: finData.mime_type || "",
            });

            this.state.phase = "done";
            this.notification.add(_t("File uploaded. Preview will appear shortly."), {
                type: "success",
            });
            if (this.props.onSuccess) {
                await this.props.onSuccess();
            }
            this.props.close?.();
        } catch (e) {
            this.state.phase = "error";
            // Odoo JSON-RPC errors carry the useful text on `data.message` or
            // `data.arguments[0]` (UserError). Fall back to `message` or the
            // stringified error for native fetch / network failures.
            this.state.error =
                e?.data?.message ||
                e?.data?.arguments?.[0] ||
                e?.message ||
                String(e);
            this.notification.add(_t("Upload failed: %s", this.state.error), {
                type: "danger",
            });
        }
    }

    // The gateway's upload_url_base is fully-qualified; initData.upload_url
    // is a relative path (e.g. /api/v1/uploads/<sid>). Resolve against the
    // base's origin so PATCH/finalize hit the gateway, not Odoo.
    _absoluteUrl(baseUrlBase, relativePath) {
        try {
            const base = new URL(baseUrlBase);
            return new URL(relativePath, base).toString();
        } catch (_e) {
            return relativePath;
        }
    }

    onClose() {
        this.props.close?.();
    }
}

async function describeHttpError(response, where) {
    let detail = "";
    try {
        const body = await response.text();
        detail = body ? ` — ${body.slice(0, 200)}` : "";
    } catch (_e) { /* swallow */ }
    return `${where} failed: HTTP ${response.status}${detail}`;
}
