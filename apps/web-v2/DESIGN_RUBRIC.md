# ShiftEZ v2 design rubric

- **Tokens** use `src/styles/tokens.css` and `app.css`; no raw Tailwind palettes or arbitrary values.
- **Accessibility** keeps disabled reasons visible to assistive technology, uses a visible focus ring, and targets 44px phone controls.
- **Identity and language** wraps user names in `<bdi>`, supports RTL through `DirectionProvider`, and keeps quiet operational screens concise.
- **Safety** preserves status and mandatory-rule meaning, uses `ArmedConfirm` for destructive actions, and never hides refusal details.
- **CSP** permits only external static CSS and scripts. No inline style attributes, style tags, HTML injection, or runtime CSS-in-JS.
- **Legends** use `Legend` and `data-lg` with `+N` rollover. Details use a single resizable `DetailsPanel`.
- **Performance** keeps foundation CSS below 80 KB raw and 16 KB Brotli, lazy-loads routes, and uses scoped query keys.
- Canonical guidance lives in root `DESIGN.md` sections on tokens, disabled-by-tokens, phone targets, `<bdi>`, quiet screens, CSP, legends, status/safety locks, and performance budgets.
