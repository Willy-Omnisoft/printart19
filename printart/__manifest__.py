{
    "name": "Printart — Gateway Integration",
    "version": "19.0.1.5.2",
    "category": "Sales",
    "summary": "Integrates the Printart Local File Gateway with Odoo "
               "(token minting, webhook handling, printart.file model, "
               "minimal internal UI).",
    "description": """
Step-6 internal UI for the Printart gateway integration.

Adds a 'Production files' notebook page to the sale.order.line nested form,
a smart button on the sale.order header, a printart.file list/form for admins,
an OWL upload widget, and an OWL download button. All preview-visibility gating
uses `preview_available_in_odoo`.
""",
    "author": "Omnisoft / Printart",
    "license": "LGPL-3",
    "depends": [
        "base",
        "sale",
        "mail",
    ],
    "data": [
        "security/printart_security.xml",
        "security/ir.model.access.csv",
        "data/ir_config_parameter_data.xml",
        "views/printart_file_views.xml",
        "views/sale_order_views.xml",
        "views/printart_menus.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "printart/static/src/js/printart_upload_button.js",
            "printart/static/src/js/printart_upload_dialog.js",
            "printart/static/src/js/printart_download_button.js",
            "printart/static/src/xml/printart_widgets.xml",
        ],
    },
    "external_dependencies": {
        "python": ["jwt"],  # PyJWT >= 2.9
    },
    "installable": True,
    "application": False,
    "auto_install": False,
}
