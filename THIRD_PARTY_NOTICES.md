# Third-party files shipped with sindex

sindex itself is under the MIT license (see `LICENSE`). The files below are included unmodified and keep their own
licenses.

## PDF.js 6.5.438 (`sindex/web/static/pdfjs/`)

From the `pdfjs-dist` package on npm, by Mozilla and contributors. Used by the file preview to show PDF files. Apache
License 2.0: `sindex/web/static/pdfjs/LICENSE`. Parts of it have licenses of their own, next to the files:

| Folder | Content | License files |
|---|---|---|
| `cmaps/` | Adobe character maps | `cmaps/LICENSE` |
| `standard_fonts/` | Foxit and Liberation fonts | `standard_fonts/LICENSE_FOXIT`, `standard_fonts/LICENSE_LIBERATION` |
| `iccs/` | Color profiles | `iccs/LICENSE` |
| `wasm/` | JBIG2, OpenJPEG and QCMS decoders | `wasm/LICENSE_*` |

To update: take `build/pdf.min.mjs`, `build/pdf.worker.min.mjs`, `web/pdf_viewer.mjs`, `web/pdf_viewer.css`,
`LICENSE`, `cmaps/`, `standard_fonts/`, `iccs/` and `wasm/` (without the QuickJS files, which only run the scripts
inside a PDF) from the new package, and change the version above.
