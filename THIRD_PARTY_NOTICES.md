# Third-Party Notices

Informational notices for third-party components this project depends on or uses at
runtime. Versions listed here follow the current `requirements.txt` /
`requirements.lock` pins; no gate compares the two files, so update this file in
the same commit as a pin bump (the OSV sweep in `.github/scripts/cve_watch.py`
reads the lock directly and does not depend on this prose).

## PyMuPDF 2.2

- **License:** dual-licensed — AGPL-3.0-only **or** Artifex commercial license.
- **Usage note (PyMuPDF's terms, not this repo's):** under PyMuPDF's own
  licensing, purely internal use by a single entity does not trigger AGPL
  obligations. That does not describe this repository: this project itself is
  licensed AGPL-3.0-only (see `LICENSE`) and is published publicly, so the
  combined work is conveyed under AGPL-3.0 with full source obligations.
  Distribution of a combined work, or offering it as a network service,
  requires either releasing the combined work's source under AGPL-3.0 or
  holding a commercial license from Artifex.
- **Security:** GHSA-434w-92hw-f2m3 / CVE-2026-82035 (path traversal in the
  font branch of `extract_objects()` in the CLI entry module) is fixed by
  commit `b2c8f3a`, which first shipped in 2.0 and is contained in the 2.2
  pin (verified 2026-12-01: the commit `b2c8f3a...2.2` compares "ahead" with
  nothing behind, so the fix is an ancestor of the 2.2 tag, and the 2.2 tag's
  `src/__main__.py` still strips both separators before writing). The
  library surface this project uses never imported that module, but the pin
  now names a fixed release, so the shipped artefact no longer carries the
  advisory — and installing into an environment that has 2.2 no longer
  downgrades it.
- **Still enforced:** this project never invokes the PyMuPDF CLI; pinned by
  `tests/test_no_dead_imports.py` (`test_no_pymupdf_cli_extract_objects_usage`),
  which rejects the vulnerable symbols and CLI invocation forms.
- **Layout model disabled on purpose:** 2.x imports an ONNX layout model and
  runs it inside `find_tables()`, which measured ~4x the whole extraction cost
  (100 drawings: 55 s on 1.28.2, 245 s on 2.0, 47 s with the model off).
  `fermi_organizer/extraction.py` turns the model off at import (it clears the
  `_layout_enabled` switch, and the hook itself on releases that install one).

## pymupdf4llm 2.2 and pymupdf_layout 2.2

- **License:** AGPL-3.0-only (Artifex), same terms as PyMuPDF above.
- Transitive dependencies of PyMuPDF 2.2. `pymupdf4llm` provides Markdown
  extraction; `pymupdf_layout` bundles the ONNX layout model (disabled here).

## networkx 3.6.1

- **License:** BSD-3-Clause. Transitive dependency of PyMuPDF 2.2.

## numpy 2.4.6

- **License:** BSD-3-Clause, plus 0BSD / MIT / Zlib for bundled components
  (`numpy`'s own LICENSES_bundled directory). Transitive dependency of PyMuPDF
  2.2 (layout model input preparation).

## onnxruntime 1.31.1

- **License:** MIT. Transitive dependency of PyMuPDF 2.2; runs the layout model
  that this project disables at import. The wheel is large (native runtime).

## pyyaml 6.0.3

- **License:** MIT. Transitive dependency of PyMuPDF 2.2.

## psutil 7.2.2

- **License:** BSD-3-Clause. Transitive dependency of PyMuPDF 2.2.

## tabulate 0.10.0

- **License:** MIT. Transitive dependency of PyMuPDF 2.2.

## flatbuffers 25.12.19

- **License:** Apache-2.0. Transitive dependency of `onnxruntime`.

## protobuf 7.36.2

- **License:** BSD-3-Clause. Transitive dependency of `onnxruntime`.

## packaging 26.3

- **License:** Apache-2.0 OR BSD-2-Clause. Transitive dependency of PyMuPDF 2.2.

## openpyxl 3.1.5

- **License:** MIT.
- Optional dependency: used only to build the `.xlsx` workbook; the tool runs
  without it (workbook skipped with a warning).

## et-xmlfile 2.0.0

- **License:** MIT.
- Transitive dependency of openpyxl.

## Tesseract OCR

- **License:** Apache-2.0 (external binary, not bundled or vendored).
- Optional at runtime: only needed for scanned (image-only) PDFs. Without it a
  scanned drawing is still placed when a readable parent's parts list names it;
  it is parked in `_orphans/` only when nothing readable defines its parent.
  5.5.5+ recommended.
- **Security, 2026-08 batch:** eight advisories for Tesseract **≤ 5.5.3**
  (CVE-2026-88047 through CVE-2026-88054, high severity): memory-safety flaws
  in legacy-model and LSTM `.traineddata` deserialization. Verified
  2026-11-19: **all eight are fixed in 5.5.4** (published 2026-10-28) — each
  advisory's fix commit is an ancestor of the 5.5.4 tag, and the release notes
  list the matching deserializer hardening. These trigger on a **malicious
  tessdata model file**, not on untrusted PDFs or rendered images.
- **Security, 2026-11-26 batch:** nine further advisories, all published
  2026-11-26 with affected **≤ 5.5.4** and patched **5.5.5** (six high, three
  medium, GHSA-only so far: GHSA-9jw8-h38w-2m69, GHSA-5vh6-g6xj-pchc,
  GHSA-f478-8362-67wj, GHSA-7wf8-58wx-cg2r, GHSA-2h39-p3c8-3vp6,
  GHSA-fhxm-qh9p-wc39, GHSA-75cw-g97f-pg6w, GHSA-xwwv-9h8h-xx8h,
  GHSA-fxpc-5x59-r9px). Eight of the nine are image-triggered rather than
  model-file-only — zone and line-finder overruns, endless loops and integer
  overflow on crafted or odd-geometry page images. Verified 2026-12-01:
  **all nine are fixed in 5.5.5** (published 2026-11-26) — `compare
  5.5.4...5.5.5` is "ahead" with nothing behind, so the 5.5.4 fixes are
  inherited too, and the release notes say "fixes nine security advisories".
- **The floor is 5.5.5.** Scope here: a hostile or merely unusual drawing is
  now the plausible trigger for the 2026-11-26 batch, not only a planted
  `.traineddata`. The CLI OCR invocations stay subprocess-bounded (120/180 s
  timeouts) and one failed strip is retried rather than aborting the page.
  The separate in-process `get_textpage_ocr` full-page pass is bounded
  differently: it runs in a daemon thread that is joined with
  `OCR_INPROCESS_TIMEOUT_SEC` = 120 s (plus a 2 s grace) and then abandoned if
  still running, since a Python thread cannot be killed. The run never hangs
  on it and the page is reported as an OCR issue, but the abandoned call can
  keep consuming resources in the background until it finishes.
  - **Standing action:** re-check upstream releases; the floor tracks the
    first release containing both advisory batches.

## Vendored inside the PyMuPDF wheel (MuPDF, Brotli)

MuPDF and Brotli ship inside the `pymupdf` wheel and have no PyPI
distribution name of their own, so the OSV sweep in `.github/scripts/cve_watch.py`
cannot query them. An advisory against either is invisible to that gate and
must be checked by hand against upstream release notes at bump time. This is
a recorded gap, not a compensating control.

## This project's own license

GNU Affero General Public License v3.0 only (`LICENSE`), matching the
AGPL-3.0-only terms of the PyMuPDF dependency: any distribution of the
combined tool (or network use of a modified version) carries the full
AGPL source and offer obligations.
