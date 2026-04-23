# Printart custom addons for Odoo 19

Odoo 19 addons repository for Printart. Intended to be used as an additional
addons path alongside the stock Odoo 19 source.

## Modules

- `printart/` — Gateway integration: `printart.file` model, JWT utilities,
  token-minting and webhook controllers. See `printart/README.md`.

## Local development

```bash
# from the Odoo source checkout (../odoo-19.0)
./odoo-bin -d printart_dev \
  --addons-path=addons,../printart19 \
  -i printart \
  --dev=xml,reload,qweb
```

## Python dependencies

Listed in `requirements.txt` at the repo root. Odoo.sh picks them up during
build; locally install with `pip install -r requirements.txt`.
