# Vendored PDF.js

ClickCert uses Mozilla's **pdfjs-dist 6.4.299**, build **d0991a0d5** (Apache-2.0),
from the official npm distribution:

- Upstream: <https://github.com/mozilla/pdf.js>
- Package: <https://www.npmjs.com/package/pdfjs-dist/v/6.4.299>
- Archive: <https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.4.299.tgz>
- Archive integrity (verified before extracting):
  `sha512-AVl138zALtfaAPvADulE0PZThbYzCBS79nL4pOSL/6Sm/4AH5A21BD9VHt97OlCuzJuCpmeZtAtkinisF4Vb1g==`

`6.4.299/manifest.json` pins every vendored upstream file's SHA-256. The files
are unmodified. The package's `legacy/build/pdf.min.mjs` and matching
`legacy/build/pdf.worker.min.mjs` live at that directory's root; `cmaps/`,
`standard_fonts/` and rendering `wasm/` resources retain their package paths.
The upstream Apache license and all included resource-specific licenses are
retained alongside those resources. QuickJS evaluation/scripting assets are not
included: ClickCert only renders PDF pages, not document JavaScript or a viewer
scripting sandbox.

## Compatibility and runtime

The official legacy build includes PDF.js's compatibility polyfills. It still
requires a modern browser with ES-module imports, module workers, canvas and
native dialog support; unsupported dialog browsers keep the authenticated
original-download link. No npm/Node runtime, CDN, third-party viewer, server-side
conversion or Python dependency is used. The package's Node engine requirement
applies to Node consumers, not this browser-only integration. Chromium rendering
is covered by `tests/test_source_reference_browser.py`; native Safari/iOS and
other browser engines require separate device verification.

All library, worker, font, CMap and image-decoder URLs resolve under Flask's
prefix-aware static URL. Only the library is lazily imported on first use;
protected original PDFs are fetched through the existing authenticated whitelist
route, never copied here. `isEvalSupported: false` disables PDF.js's optional
JavaScript evaluation optimization. No annotation/action/scripting UI is mounted.

## Updating

1. Select an official pinned package and verify its npm archive integrity.
2. Replace library **and matching worker** together, preserving licenses and
   resource paths; regenerate the per-file manifest from the verified archive.
3. Update the versioned asset directory, reader template and pinned tests. Bump
   the reader CSS/JS query revision if those shipped files change.
4. Run the hash test and real worker/render, navigation/zoom, lifecycle/error,
   authenticated-download and root/subpath browser checks. Synthetic fixture
   PDFs/screenshots only; do not modify or log source-bank content.
