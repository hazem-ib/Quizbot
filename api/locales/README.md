# Language files

One file per language: `en.json` (English, shown now) and `ar.json`
(Arabic, preserved in full). Both use the same stable keys under
`strings`; only the values differ.

To add a language later, copy `en.json` to `<code>.json`, set `_meta`
(code, name, dir), and translate the values keeping every key. The
server discovers files in this folder automatically; no interface
logic changes are needed. There is intentionally no language button
in the UI right now.
