# PDF Drawing Organizer

[![pytest](https://github.com/artgaurav16420-oss/Organizer/actions/workflows/pytest.yml/badge.svg)](https://github.com/artgaurav16420-oss/Organizer/actions/workflows/pytest.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

Sorts engineering PDF drawings into a nested folder tree derived from the BOM
(PARTS LIST) tables inside each drawing, using the title block `NAME` for folder
names. The BOM is the **only source of truth** for parent-child edges; `USED ON`
is cross-checked but never used for placement (a `USED ON` that names a parent the
parent's BOM does not list is reported as a USED ON bug). Superseded revisions,
unapproved `CHK` drawings, scanned (image-only) PDFs via OCR, and incremental
batches are all handled.

> **This repository holds program files only.** Input PDFs, the organized tree,
> reports and Excel workbooks all live in the input folder you pass.

## Contents

- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Flags](#flags)
- [Outputs](#outputs)
- [How placement works](#how-placement-works)
- [AI agent usage](#ai-agent-usage)
- [Recovery and safe operation](#recovery-and-safe-operation)
- [Known limits](#known-limits)
- [Project layout](#project-layout)
- [Tests](#tests)
- [Licensing and dependencies](#licensing-and-dependencies)

## Requirements

| Component | Requirement |
|---|---|
| Python | 3.11 or newer |
| PyMuPDF | `==2.2` (required) |
| openpyxl | `==3.1.5` (optional — only the `.xlsx` workbook) |
| Tesseract OCR | Optional — needed only for scanned (image-only) PDFs; 5.5.5+ recommended |

Tesseract is auto-detected via the `TESSERACT_EXE` environment variable, then `PATH`,
then the common install directories (`C:\Program Files\Tesseract-OCR`,
`C:\Program Files (x86)\Tesseract-OCR`, `%LOCALAPPDATA%\Programs\Tesseract-OCR`).
Without it, scanned (image-only) PDFs are still scanned and logged — but they are not
orphaned by definition: a drawing that a *readable* parent's text-layer parts list
names is still placed under that parent. `--no-ocr` removes the ability to read the
scanned sheet itself (its own NAME and its own parts list), not placement by a parent.

## Install

```bash
pip install --require-hashes -r requirements.lock
```

That is the install CI and the release wheel are tested against. `requirements.txt`
is the human-edited source; `requirements.lock` is generated from it with
`uv pip compile requirements.txt --generate-hashes -o requirements.lock` and pins
the full transitive closure with SHA-256 hashes. Compile on a **Python 3.11**
interpreter: resolving on 3.12 picks 3.12-only wheels and the hashed install then
fails on the 3.11 CI leg. Installing `requirements.txt` directly resolves
pymupdf's eleven transitive dependencies unpinned, so use it only while changing
a pin.

`pip install -e .` (or installing the built wheel) adds the `fermi-organize` console
command; `python -m fermi_organizer.cli` runs from a repository checkout without any
install. The workbook is optional: install the `[excel]` extra (`pip install -e ".[excel]"`
from a checkout, or `pip install openpyxl` alongside an installed wheel) to get
`openpyxl`; without it every run still places files and writes the `.txt` report, the
workbook is skipped.

## Quick start

Always dry-run first, review the printed plan, then execute:

```bash
# 1. dry run — prints the plan, copies nothing
python organize_fermi_pdfs.py "D:\data\drawings" --output "D:\data\drawings\Output" --dry-run

# 2. execute the reviewed plan
python organize_fermi_pdfs.py "D:\data\drawings" --output "D:\data\drawings\Output"

# 3. later batches feeding the SAME output tree (input folder may differ)
python organize_fermi_pdfs.py "D:\data\more-pdfs" --incremental --output "D:\data\drawings\Output" --dry-run
python organize_fermi_pdfs.py "D:\data\more-pdfs" --incremental --output "D:\data\drawings\Output"

# 4. an existing tree needs correcting (naming/placement rules changed since it
#    was built, a drawing was parked in _orphans/ or archived by mistake):
#    repair reads ONLY the tree, and never a source folder
python organize_fermi_pdfs.py "D:\data\drawings\Output" --repair --dry-run
python organize_fermi_pdfs.py "D:\data\drawings\Output" --repair
```

Without `--output` the tree is organized **in place**, in the input folder itself.
`<input-folder>/Output` is the usual target when you want to keep it separate.

## Flags

| Flag | Effect |
|---|---|
| `--output <dir>` | Organized tree target (default: the input folder itself — in-place). |
| `--dry-run` | Print the plan without copying files. Still rebuilds the `.xlsx` workbook and its history sidecar, and writes the timestamped `.txt` report when the output folder existed when the run started; a missing `--output` folder is created for the workbook only. Always run this first. |
| `--incremental` | Process only stems not already in the output tree, plus stored `_orphans/` (adoption). With nothing new to place the run stops after a zero-count summary; the only write on that path is retiring a stored `_orphans/` copy whose stem was just archived as an older parked revision. When the batch **has** new PDFs, existing organized folders stay in place but their **names are re-applied to this run's plan** — a folder you renamed by hand (or that older naming rules produced) is renamed back, and a folder whose planned parent changed is moved. A new revision still supersedes an old one. |
| `--repair` | Re-apply the current decisions to an **existing** tree given as the positional folder (no source scan; rejects `--output`/`--incremental`/`--rekey-titleblock`). Renames folders to the current name plan, moves a folder onto its planned parent, adopts a drawing wrongly parked in `_orphans/`, promotes a `_superseded/` copy whose revision out-ranks the live drawing, and removes duplicate folders — deleting a folder only when every file in it has a byte-identical copy at a planned path. Places nothing that is absent from the tree. Read `--dry-run --repair` first: a hand-renamed or hand-moved folder is reverted. |
| `--no-ocr` | Disable the OCR fallback for scanned PDFs. |
| `--jobs N` | Parallel extraction workers (`0` = auto = CPU count, `1` = serial, maximum 256; a larger value is a usage error). |
| `--rekey-titleblock` | Trust the title block over the filename: re-key a misnamed **text-layer** PDF to its title-block drawing number (revision adopted, copied file renamed). Only when no drawing of that number already exists in the run; scanned (OCR) numbers never rename a file. |

Input is scanned recursively — every `*.pdf` under the input folder counts, at any
depth, except those under a top-level `Output/` (case-insensitive) or `_`-prefixed
folder, plus the run's own `--output` folder by resolved path (whatever it is
named). A nested `sub/Output/` **is** scanned.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Normal outcome — orphans, `CHK` files and missing BOM references are reported but still exit 0. |
| `1` | Refused before writing: input folder missing/not a directory, no PDFs found, output folder could not be created, or another run holds the lock. Any *unexpected* crash also exits 1, and that one can happen **after** copies were written — so treat 1 as "check the tree" rather than "nothing happened". |
| `2` | Ended non-successfully after starting: an over-cap placement refusal (see *Known limits*; report + workbook **are** written), a `--repair` run that left folders needing manual review (report + workbook **are** written), the run lock being lost mid-run (report + workbook are **not** written — the tree may hold partial writes), **or** an argument error (argparse rejects the flags before any run: no report, no workbook). |
| `130` | Interrupted with Ctrl-C. The run lock is normally released on the way out (an interrupt landing between phases can leave it, and it is stolen after the 2 h stale window); files already copied stay in the tree. |

Scripts should treat `2` as "inspect the log and the output folder" rather than a
crash. For the three run outcomes, whether the artifacts exist tells the cases apart
(report + workbook present = placement refusal or repair review needed; absent = lock
lost). An argument error never produces either.

## Outputs

Everything is written under the output folder:

| Path | Contents |
|---|---|
| `<Output>/` | The organized tree: `{DRAWING_NUMBER} {PART NAME}` folders nested per the BOM hierarchy. |
| `<Output>/_superseded/` | Older revisions and `CHK` files replaced by an approved `DWG` counterpart, plus watermarked duplicates of a revision that a non-watermarked copy won. |
| `<Output>/_orphans/` | Drawings with no parent seen yet; a future incremental or repair run adopts them automatically when their parent arrives. |
| `<Output>/organize_fermi_report.xlsx` | Live status workbook, rebuilt after every run (see sheets below). |
| `<Output>/organize_fermi_pdfs_report_*.txt` | Full text log of each run, including missing BOM references and OCR recovery details. |
| `<Output>/.fermi_organizer.lock` | Run lock, held for the duration of one run (see Known limits). |
| `<Output>/.fermi_organizer_org_cache.json` | Extraction cache of already-organized PDFs (BOM/USED ON/NAME keyed by file size, mtime and ctime). Safe to delete; the next run re-extracts them. |
| `<Output>/organize_fermi_report.xlsx.history.json` | Run-history sidecar for the workbook, preserved across rebuilds. |

Workbook sheets: Dashboard, Missing (download list), CHK, Scanned (image-only PDFs
read via OCR), Watermark, Orphans, Superseded, Roots (root drawings and their
`USED ON`), Skipped roots (roots dropped by the fan-out cap), USED ON check (BOM vs
`USED ON` mismatches in both directions), Title block check (filename vs the
drawing's own title block), Files, Run History.

The sheets that list drawings (Files, Orphans, Superseded, CHK, Scanned,
Watermark, Roots, Skipped roots, USED ON check, Title block check) link each row to its PDF, so
it can be opened straight from the workbook. A drawing stays plain text when no
file in the tree carries its stem, or when the relative target would exceed
Excel's 255-character hyperlink limit. Missing, Dashboard and Run History carry
no drawing links. A link opens what is in the tree now: `--repair`
and `--repair --dry-run` link every resolvable sheet because they read that
tree, while a `--dry-run` leaves the review sheets plain since a row can
describe an input PDF the tree does not hold yet.

## How placement works

- **BOM only.** A child is placed under a parent because the parent's parts list
  names it. `USED ON` is a cross-check, never a placement source.
- **Revision ranking.** `CHK` (unapproved) ranks below no-revision, which ranks below
  `A`, `B`, … `Z`, then two-letter revisions `AA`, `AB`, … (a two-letter revision beats
  any single letter); the highest revision wins and older ones are archived.
- **Sibling sheets are not revisions.** Sheets of one drawing (`F10126106_A___DWG1` /
  `F10126106_A___DWG2` — a plain stem tied with its sheeted exports counts too) all stay
  active at the top rank, each placed from its own `NAME`, because a dropped sheet would
  orphan its BOM children. Only duplicate exports of the *same* sheet collapse to the
  first-seen copy. A BOM reference to the drawing brings in every sibling sheet.
- **Duplicate stems.** Hyphen/underscore/numeric-prefix variants of one filename
  canonicalize to the same stem, so they are treated as the same revision. The copy
  used in the tree is chosen before extraction: non-watermarked beats watermarked,
  then a text-layer copy beats a scanned one, then the shallowest path wins, then
  lexicographic order.
- **Title block check.** The number, revision and `NAME` printed in each drawing's own
  title block are compared against the filename; disagreements are listed in the
  Title block check sheet. Placement follows the filename unless
  `--rekey-titleblock` opts into title-block authority.
- **Cycles.** A cycle in the BOM graph is broken and reported rather than looping.

## AI agent usage

An operator runbook for AI agents ships with the repository at
`.opencode/skills/pdf-organizer/SKILL.md`. OpenCode discovers it automatically in
any session started inside a clone, and other agent tools can be pointed at the same
file. It encodes the safe workflow (dry-run → review → execute), flag decisions, how
to summarize a run, guardrails (originals are never modified) and troubleshooting.

To organize a folder from outside a clone, install the repository's dependencies
(`pip install --require-hashes -r requirements.lock`, plus `pip install -e .` for the
module form) and run from the repository root:

```bash
python -m fermi_organizer.cli "D:\data\drawings" --output "D:\data\drawings\Output" --dry-run
```

The input folder may live anywhere on disk; only the *invocation* needs the repository
as the working directory (or the repository's venv interpreter, which works from any
directory once installed editable).

## Recovery and safe operation

- Original PDFs are **never modified or deleted** — keep them as your backup. Only the
  organized tree is mutated (copies, supersede swaps, moves).
- Always run `--dry-run` first and review the printed plan before executing.
- Supersede swaps archive the old revision under `_superseded/` before replacing it in
  the tree; adopted files remain available under `_orphans/` until they are placed.
- An interrupted run is safe to re-run: every run rebuilds its plan from the input PDFs
  and re-applies it, so a full re-run rebuilds the tree from the input PDFs and an
  incremental re-run renames a live folder back to the plan when the batch has new PDFs.
- One run per output folder at a time, enforced by `<output>/.fermi_organizer.lock`:
  a second concurrent run refuses with an error instead of racing the first
  (locks older than 2 h are stolen with a warning — a crashed run leaks its
  lock). A run killed mid-copy or mid-supersede leaves `*.supersede_tmp.*` /
  `*.copy_tmp.*` staging files behind (the PDF scans never match them), and the
  next run's startup sweep removes them.
- A failing filesystem operation (copy, move, `mkdir`) logs a warning and the run
  continues rather than aborting.

## Known limits

- Paths are capped at 250 units of the OS path limit (`MAX_PATH`). On Windows the
  guard counts UTF-16 code units (`treescan.path_units`), so a character outside the
  Basic Multilingual Plane counts twice and a path of 125 such characters is already
  at the cap. On POSIX it counts characters, while the filesystem enforces byte
  limits (255 bytes per name component), so a multibyte folder name near the cap can
  still be refused by the OS — the cap is a margin against the Windows limit, not a
  POSIX byte guarantee. A placement that would exceed it is
  **skipped with a warning only** and the run still exits 0, so an incomplete tree can
  look like a normal outcome — check the report's `Skipped N path(s) due to length
  limits` line when the output root is deeply nested. At that depth the `.txt` report
  and the workbook's history sidecar can also fail to save (warning, still exit 0).
- Rare drawing layouts can defeat the parts-list detector. OCR values are
  shape-validated and only match indexed drawing numbers, so misreads are rare — but a
  misread that collides with a different indexed number can still attach a wrong BOM
  edge. Treat OCR-derived edges as best-effort.
- The OCR parts-list reader is tuned for the common bottom-up parts-list layout (rows
  above the `ITEM`/`FERMI#` header) and was verified against scanned drawings with
  text-layer twins. Scanned title-block number, revision and `NAME` are best-effort —
  Tesseract sometimes misses the small labels entirely.
- Sheets are A0-A4. Scans stored at the scanner's dpi (1 px = 1 pt) are normalized to
  ISO page points and the OCR render is pixel-capped, but the smallest text on 153 dpi
  A0 scans sits at Tesseract's reliability edge (occasional digit misreads, e.g.
  `F10144633` read as `F10144635`).
- Missing drawings (BOM references with no matching PDF) and `CHK` stems are listed for
  download; `CHK` files are retired automatically once their approved `DWG` arrives in
  any input folder.
- Watermark detection is best-effort: watermark layers, transparent/diagonal/light
  large text, stamp annotations, and common phrases (`UNCONTROLLED`, `PRE-RELEASED`,
  `DRAFT`, `PRELIMINARY`, …). The evidence is listed in the Watermark sheet — verify
  before acting.
- Losing copies of a same-revision duplicate stay in the input folder; only watermarked
  losers are archived in `_superseded/`.
- Over-cap fan-out (10,000 planned copies) skips the largest root assemblies
  instead of refusing the run: skipped roots are reported and never placed,
  while the rest of the tree is built (the CLI exits 2 so the skip is
  noticed). A second bound refuses the name/placement plan itself at 80,000
  planned root-to-leaf paths (copy cap x 8); that also ends at exit 2.
- Network-share output (SMB/NFS, lab drives) is not lock-safe: those filesystems
  do not reliably honor the exclusive-create the run lock depends on, so two
  runs against one shared output can both proceed. This includes mapped drive
  letters and Linux NFS mounts that present as local paths — only Windows UNC
  paths get a CLI warning, since the rest cannot be detected. Prefer local
  output; if the tree must live on a share, coordinate runs manually.
  (The lock file itself, `<output>/.fermi_organizer.lock`, is a dotfile: on
  Windows dotfiles are not hidden, so Explorer shows it — harmless, leave it
  alone.) A run paused past the 2 h stale window (sleep, SIGSTOP, VM pause)
  may wake to find its lock stolen; it then stops with an error (CLI exit 2)
  before its next tree change instead of writing into the other run's tree.

## Project layout

```text
organize_fermi_pdfs.py     launcher (thin shim)
fermi_report_xlsx.py       live Excel workbook writer (openpyxl, optional)
fermi_organizer/
  __init__.py              pymupdf-direct import guard (never the legacy `fitz` shim)
  cli.py                   argparse + logging + report wiring
  config.py                constants + regexes + OCR geometry
  extraction.py            BOM/USED ON/NAME extraction + OCR fallback + run-scoped OCR context
  graph.py                 pure algorithms: revision ranking, matching, cycles, planned paths
  treescan.py              read-only tree layer (stdlib-only; the workbook imports this, never fsops)
  naming.py                folder naming + path-length shortening
  fsops.py                 input indexing, placement, tree scans, supersede/orphan copies, repair reconcile
  runmodes.py              run_full + run_incremental + run_repair (return a structured run context)
  report_glue.py           tree-derived NAME fallback
tests/                     pytest suite (PDFs generated at test time)
```

See [`AGENTS.md`](AGENTS.md) for the architecture notes, invariants and test gates that
contributors and coding agents need.

## Tests

```bash
# The runtime and dev locks are hash-pinned separately; install both.
pip install --require-hashes -r requirements.lock
pip install --require-hashes -r requirements-dev.txt
python -m pytest -q
```

`uv pip install --python .venv -r requirements.lock -r requirements-dev.txt -e .`
is the hashed equivalent used by the project venv.

Fixtures generate their PDFs at test time, so no binaries are checked in and Tesseract
is not required.

## Licensing and dependencies

- Licence: **AGPL-3.0-only** (decided — see `LICENSE`). Third-party licences:
  [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). PyMuPDF is dual-licensed
  AGPL/commercial, so redistributing a combined work carries the AGPL obligations
  described there.
- Security policy: [`SECURITY.md`](SECURITY.md).
- PyMuPDF: **pinned to the fixed release**, `==2.2`. It carries the fix for
  GHSA-434w-92hw-f2m3 / CVE-2026-82035 (a path traversal in the PyMuPDF **CLI**
  font path — `extract_objects()` in `src/__main__.py` — which this project
  never imported anyway, and still does not). 2.2 (2026-11-25) is a linear
  successor of 2.1 with the same dependency set and the same `>=3.11` floor,
  and it fixes 2.0's `Table.extract()` decimal-point regression, which 2.1
  still carried. Moving to 2.0 required dropping
  the Python 3.10 floor, since 3.10 reached end of life on 2026-10-01; see
  [`docs/adr/0004-python-311-floor.md`](docs/adr/0004-python-311-floor.md).
  The ONNX layout model 2.x imports is disabled at import: it makes
  `find_tables()` ~4x slower for no benefit to parts lists.
- Tesseract OCR: 5.5.5 or newer recommended. 5.5.4 fixed the eight model-file
  deserialization advisories (CVE-2026-88047..-88054) that applied to 5.5.3
  and earlier, which trigger only on a malicious tessdata `.traineddata`, never
  on drawings. 5.5.5 fixes nine further advisories (2026-11-26, six of them
  high), eight of which are triggered by crafted or odd-geometry page images
  rather than a model file — the floor moved again for that reason. The CLI
  OCR passes are subprocess-bounded (a timeout kills the child), but the
  in-process full-page pass is not: its thread is joined with a 120 s timeout
  and then abandoned, so a run never hangs on it while the call itself may
  keep running. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
