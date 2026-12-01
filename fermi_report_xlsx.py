"""Live Excel report for the Fermi PDF organizer.

Rebuilt after every run from the run's counters + a live disk scan of the output
folder, so the workbook always shows the current status of the tree.
Sheets: Dashboard, Missing, CHK, Scanned, Watermark, Orphans, Superseded,
Roots, USED ON check, Title block check, Files (live tree), Run History.
Run History survives rebuilds via a sidecar JSON.

Layout contract (pinned by tests): every list sheet has its header in row 1 and
data from row 2; Dashboard card 1 is label B5 / value B6.

Values are written by the organizer at run time (a snapshot, not formulas);
Files / Orphans / Superseded counts come from a live disk scan at that moment.

openpyxl is optional; when it is missing the workbook is skipped gracefully.
"""
import json
import os
import re
import shutil
import traceback
from pathlib import Path
from typing import TypedDict


class WorkbookContext(TypedDict):
    """Typed context dictionary consumed by build_workbook."""
    output: str
    run_mode: str
    run_time: str
    counters: dict
    missing: list
    chk: list
    orphans: list
    roots: list
    mismatches: list
    used_on_bugs: list
    titleblock_mismatches: list
    scanned: list
    watermarks: list
    report_txt: str
    names: dict
    placement_refused: bool
    skipped_roots: list  # [(stem, n_children)]; optional, absent in older callers

try:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.chart.label import DataLabelList
    from openpyxl.chart.series import DataPoint
    from openpyxl.comments import Comment
    from openpyxl.formatting.rule import DataBarRule, FormulaRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.hyperlink import Hyperlink
    from openpyxl.worksheet.properties import PageSetupProperties
    _OPENPYXL_OK = True
except ImportError:
    _OPENPYXL_OK = False

from fermi_organizer.config import canonical_stem  # noqa: E402
from fermi_organizer.treescan import scan_output_tree  # noqa: E402
from fermi_organizer.graph import (  # noqa: E402
    revision_letter_rank,
    revision_token,
    sheet_token,
)

# ---------------------------------------------------------------- design tokens
FONT = "Arial"
DARK = "1F3864"        # header navy
NAVY = "2E5AAC"        # links / accents
INK = "1F2937"         # body text
MUTED = "596377"       # secondary text (WCAG AA on tinted fills)
LINE = "E5E7EB"        # hairlines
STRIPE = "F8FAFC"      # zebra rows
PANEL = "F1F5F9"       # note panels / card-less areas
WHITE = "FFFFFF"

# Severity palettes: tint fill, strong text, accent (tab / card edge / chart).
PAL = {
    "red":    {"fill": "FDE2E1", "text": "9B1C1C", "accent": "DC2626"},   # action required
    "amber":  {"fill": "FEF3C7", "text": "92400E", "accent": "D97706"},   # review
    "orange": {"fill": "FFE8D5", "text": "9A3412", "accent": "EA580C"},   # parked
    "grey":   {"fill": "E5E7EB", "text": "374151", "accent": "6B7280"},   # archived
    "green":  {"fill": "DCFCE7", "text": "166534", "accent": "16A34A"},   # ok / active
    "blue":   {"fill": "DBEAFE", "text": "1E40AF", "accent": "2563EB"},   # info
}

if _OPENPYXL_OK:
    HAIR = Side(style="thin", color=LINE)
    ROW_BORDER = Border(bottom=HAIR)
    PILL_EDGE = Side(style="medium", color=WHITE)
else:
    HAIR = ROW_BORDER = PILL_EDGE = None

# Run-history cap: single source for both the sidecar save and the sheet render
# (the two must agree or the saved file and the displayed table drift).
HISTORY_MAX_RUNS = 200
# 2: the "Missing" column counts distinct part numbers. Rows written by 1 (or
# by an unversioned sidecar) counted (parent, part) pairs, so they are marked
# " (pairs)" on load: the number stays visible, and the trend chart does not
# draw two different units as one line.
HISTORY_VERSION = 2
# Fields per Run History row (the header in `_history_sheet` has one title for
# each). A sidecar row shorter than this is corrupt, not short: the sheet reads
# every field, so it is rejected with the rest of an unreadable sidecar.
HISTORY_FIELDS = 8
MAX_COL_WIDTH = 64
ROW_H = 21


# -------------------------------------------------------------------- helpers
_STYLE_FONT = {}
_STYLE_FILL = {}
_STYLE_ALIGN = {}


def _font(size=10, bold=False, color=INK, italic=False, underline=None):
    """Cached Font: a rebuild must not allocate one per cell (5x on 25k cells)."""
    key = (size, bold, color, italic, underline)
    font = _STYLE_FONT.get(key)
    if font is None:
        font = _STYLE_FONT[key] = Font(
            name=FONT, size=size, bold=bold, italic=italic, color=color,
            underline=underline)
    return font


def _solid(hex_color):
    """Cached solid PatternFill (same reason as _font)."""
    fill = _STYLE_FILL.get(hex_color)
    if fill is None:
        fill = _STYLE_FILL[hex_color] = PatternFill("solid", fgColor=hex_color)
    return fill


def _align(horizontal, vertical="center", indent=0, wrap=False):
    """Cached Alignment for the list-sheet body cells."""
    key = (horizontal, vertical, indent, wrap)
    align = _STYLE_ALIGN.get(key)
    if align is None:
        align = _STYLE_ALIGN[key] = Alignment(
            horizontal=horizontal, vertical=vertical, indent=indent, wrap_text=wrap)
    return align


def _page_setup(ws):
    """Landscape, fit to one page wide, header row repeats when printed."""
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.print_options.horizontalCentered = True
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.5


def _hdr(ws, headers, widths, tab=None, aligns=None):
    """Header row 1 + freeze panes + widths + no gridlines + tab color."""
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 100
    if tab:
        ws.sheet_properties.tabColor = PAL[tab]["accent"] if tab in PAL else tab
    for i, (h, w) in enumerate(zip(headers, widths, strict=False), start=1):
        c = ws.cell(row=1, column=i, value=h)
        _inert_text(c)
        c.font = _font(10, True, WHITE)
        c.fill = _solid(DARK)
        horiz = (aligns[i - 1] if aligns else "left")
        c.alignment = Alignment(horizontal=horiz, vertical="center",
                                wrap_text=True, indent=1 if horiz == "left" else 0)
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "A2"
    _page_setup(ws)
    ws.print_title_rows = "1:1"


def _pill(cell, palette):
    """Status pill: tinted fill, bold strong text, white inset edge."""
    p = PAL[palette]
    cell.fill = _solid(p["fill"])
    cell.font = _font(9, True, p["text"])
    cell.alignment = Alignment(horizontal="center", vertical="center")
    cell.border = Border(left=PILL_EDGE, right=PILL_EDGE, top=PILL_EDGE, bottom=PILL_EDGE)


def _link(cell, target, bold=False):
    """Hyperlink styled as a link; failures or targets > 255 chars leave the plain value.

    "#'Sheet'!A1" targets become in-workbook locations (no external relationship).
    """
    if not target or len(str(target)) > 255:
        return
    try:
        if str(target).startswith("#"):
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=str(target)[1:])
        else:
            cell.hyperlink = target
        cell.font = _font(10, bold, NAVY, underline="single")
    except (ValueError, OSError, TypeError):  # pragma: no cover - openpyxl rejects only malformed targets
        pass


def _file_uri(path):
    try:
        return Path(path).absolute().as_uri()
    except (ValueError, OSError):  # pragma: no cover - relative/odd paths
        return None


def _file_link(path, output):
    """Short, portable hyperlink target for a file under `output`.

    The workbook is written into the output root, so a relative target - which
    Excel resolves against the workbook's folder - both survives moving or
    copying the tree and fits Excel's 255-character hyperlink limit. A
    'file:///...%20...' URI percent-encodes every space and comma and pushes
    deep paths past that limit (51 files were left unlinked).
    """
    try:
        return Path(path).relative_to(Path(output)).as_posix()
    except (ValueError, TypeError):
        return _file_uri(path)


def _stem_linker(live, output, enabled=True):
    """stem -> hyperlink target for every PDF the live tree scan found.

    `enabled` False returns a lookup that never matches: a dry run over a
    separate input describes PDFs the tree does not hold yet, so the scan only
    finds the previous run's copy and a link would open the wrong drawing.

    The diagnostic sheets name a drawing, not a path, so they had nothing to
    point at. Keys are the canonical stem, which unifies the `---` and `___`
    spellings of the same drawing, plus the raw stem. A stem that matches no
    file stays plain text: guessing a same-base sheet would link the wrong
    drawing, which is worse than no link.
    """
    targets = {}
    # Active copies first, then parked orphans, then the archive: a superseded
    # twin shares the canonical stem, and sorting by path alone puts
    # `_superseded/` first, so the links would open the old revision.
    for group in ((live["tree"], live["orph"], live["sup"]) if enabled else ()):
        for pdf in sorted(group, key=lambda q: str(q).lower()):
            target = _file_link(pdf, output)
            if not target:
                continue
            for key in (canonical_stem(pdf.stem), pdf.stem):
                if key:
                    targets.setdefault(key.upper(), target)

    def link(stem):
        return targets.get(str(stem).upper()) if stem else None

    return link


def _rel(path, output):
    try:
        return str(Path(path).relative_to(Path(output)))
    except (ValueError, TypeError):
        return Path(path).name


def _autofit(ws, ncols, nrows, minimums, cap=MAX_COL_WIDTH):
    """Widen columns to their content (rows 2..nrows+1), capped; never shrink."""
    if nrows == 0:
        return

    max_lens = [0] * ncols
    for row in ws.iter_rows(min_row=2, max_row=nrows + 1, min_col=1, max_col=ncols, values_only=True):
        for ci, val in enumerate(row):
            if val is not None:
                str_len = len(str(val))
                if str_len > max_lens[ci]:
                    max_lens[ci] = str_len

    for ci, longest in enumerate(max_lens, start=1):
        want = min(cap, longest + 4)
        cur = minimums[ci - 1] if ci - 1 < len(minimums) else 10
        ws.column_dimensions[get_column_letter(ci)].width = max(cur, want)


def _side_note(ws, ncols, title, text, palette="blue"):
    """About-this-sheet panel right of the table, plus a way back."""
    col = ncols + 2
    L = get_column_letter(col)
    ws.column_dimensions[get_column_letter(ncols + 1)].width = 3
    ws.column_dimensions[L].width = 46
    p = PAL[palette]
    h = ws.cell(row=1, column=col, value=title)
    _inert_text(h)
    h.font = _font(10, True, p["text"])
    h.fill = _solid(p["fill"])
    h.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.merge_cells(start_row=2, start_column=col, end_row=7, end_column=col)
    body = ws.cell(row=2, column=col, value=text)
    _inert_text(body)
    body.font = _font(9, False, INK)
    body.fill = _solid(PANEL)
    body.alignment = Alignment(wrap_text=True, vertical="top", indent=1)
    back = ws.cell(row=8, column=col, value="\u2190 Back to Dashboard")
    _inert_text(back)
    _link(back, "#'Dashboard'!A1", bold=True)
    back.alignment = Alignment(vertical="center", indent=1)


def _empty_state(ws, ncols, message):
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncols)
    c = ws.cell(row=2, column=1, value=message)
    _inert_text(c)
    c.font = _font(10, True, PAL["green"]["text"])
    for ci in range(1, ncols + 1):
        ws.cell(row=2, column=ci).fill = _solid(PAL["green"]["fill"])
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[2].height = 28


_FORMULA_PREFIXES = ("=", "@", "+", "-", "\t", "\r")


_ILLEGAL_XLSX = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean(v):
    """Strip characters openpyxl rejects on assignment.

    PDF-derived NAMEs can carry C0 control bytes (a text-layer NAME with a
    literal \\x01 is enough). openpyxl raises IllegalCharacterError - an
    Exception subclass, not ValueError - from ws.cell, so without this the
    whole workbook aborts and the run exits 0 with no .xlsx at all. Tab,
    newline and CR are legal and kept.
    """
    return _ILLEGAL_XLSX.sub("", v) if isinstance(v, str) else v


def _inert_text(cell):
    """Force a leading formula-trigger string to text.

    PDF-derived names/notes starting with '=', '@', '+', '-', '\t', or '\r'
    could otherwise be saved/exported as formulas that spreadsheet tools
    evaluate on open (formula injection via drawing content).
    """
    if isinstance(cell.value, str) and cell.value.startswith(_FORMULA_PREFIXES):
        cell.data_type = "s"


def _table(ws, headers, widths, rows, *, tab, aligns=None, pills=None,
           link_first=None, link_cols=None, empty="Nothing to show", note=None,
           first_bold=True, max_width=MAX_COL_WIDTH):
    """Generic list sheet: header row 1, zebra rows from row 2, optional pills.

    rows: list of value lists.  pills: {col_index: palette | callable(row)->palette}
    link_first: optional callable(row_index, row)->target for column 1.
    link_cols: {column_index: callable(cell_value)->target} for any column.
    """
    aligns = aligns or ["left"] * len(headers)
    _hdr(ws, headers, widths, tab=tab, aligns=aligns)
    ncols = len(headers)
    if not rows:
        _empty_state(ws, ncols, f"\u2713  {empty}")
    for ri, vals in enumerate(rows, start=2):
        ws.row_dimensions[ri].height = ROW_H
        stripe = STRIPE if ri % 2 == 1 else WHITE
        for ci, v in enumerate(vals, start=1):
            c = ws.cell(row=ri, column=ci, value=_clean(v))
            _inert_text(c)
            c.fill = _solid(stripe)
            c.border = ROW_BORDER
            c.font = _font(10, first_bold and ci == 1, INK)
            horiz = aligns[ci - 1]
            # No wrapping: rows stay one line tall; the last column may overflow
            # into the empty space to its right.
            c.alignment = _align(horiz, indent=1 if horiz == "left" else 0)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                c.number_format = "#,##0"
        if pills:
            for ci, pal in pills.items():
                key = pal(vals) if callable(pal) else pal
                _pill(ws.cell(row=ri, column=ci), key)
        if link_first:
            target = link_first(ri - 2, vals)
            if target:
                _link(ws.cell(row=ri, column=1), target, bold=True)
        for ci, make in (link_cols or {}).items():
            target = make(vals[ci - 1])
            if target:
                _link(ws.cell(row=ri, column=ci), target, bold=True)
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{len(rows) + 1}"
        _autofit(ws, ncols, len(rows), widths, max_width)
    if note:
        _side_note(ws, ncols, note[0], note[1], note[2] if len(note) > 2 else "blue")
    return ncols


def _scan_tree(output):
    """Live disk scan of the output folder -> {'tree','sup','orph'} path lists."""
    return scan_output_tree(output)


def _hist_path(xlsx_path):
    return Path(str(xlsx_path) + ".history.json")


def _history_payload(data):
    """(rows, legacy) from a sidecar payload.

    Raises ValueError for anything that is not one of the two known shapes, so
    the caller treats it like any other unreadable sidecar. Each row is checked
    too: `list(r)` on the sheet path would raise on a bare null, `_table`
    indexes its eight alignment entries, and openpyxl refuses a dict or list
    cell while writing, so a short, oversized or non-scalar row would abort the
    workbook; corrupt history must cost the trend, never the workbook.
    """
    if isinstance(data, dict):
        rows = data.get("runs")
        if not isinstance(rows, list):
            raise ValueError("run history is not a list")
        legacy = data.get("version") != HISTORY_VERSION
    elif isinstance(data, list):
        rows, legacy = data, True
    else:
        raise ValueError("run history is not a list")
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != HISTORY_FIELDS:
            raise ValueError(f"run history row is not a list of {HISTORY_FIELDS} fields")
        for cell in row:
            if cell is not None and not isinstance(cell, (str, int, float)):
                raise ValueError(
                    f"run history row holds a {type(cell).__name__}, not a sheet cell")
    return rows, legacy


def _mark_legacy_missing(rows):
    """Annotate pre-v2 rows: their Missing value counted (parent, part) pairs.

    A string cannot enter the chart's numeric series, so the historical point
    is left out of the trend instead of being compared with a distinct-part
    count. The sheet still shows the old number and its unit.
    """
    marked = []
    for row in rows:
        # `_history_payload` guarantees a list/tuple of HISTORY_FIELDS fields.
        if isinstance(row[4], int) and row[4]:
            row = list(row)
            row[4] = f"{row[4]} (pairs)"
        marked.append(row)
    return marked


def _load_history(xlsx_path, log=None):
    hist = _hist_path(xlsx_path)
    if not hist.exists():
        # A sidecar that was never written is normal, not a warning.
        return []
    try:
        data = json.loads(hist.read_text(encoding="utf-8"))
        rows, legacy = _history_payload(data)
        return _mark_legacy_missing(rows) if legacy else rows
    except Exception as e:
        # Deliberately broad: the sidecar is untrusted input (hand-edited or
        # truncated JSON can raise beyond ValueError, e.g. RecursionError on
        # deep nesting) and run history is optional - never kill the run.
        (log or print)(f"WARNING: run history not loaded ({hist}): "
                       f"{type(e).__name__}: {e}")
        for line in traceback.format_exc().rstrip().splitlines():
            (log or print)(f"    {line}")
        if hist.exists():
            try:
                shutil.copy2(hist, str(hist) + ".corrupt")
            except OSError:
                pass
        return []


def _save_history(xlsx_path, rows, log=None):
    hist = _hist_path(xlsx_path)
    tmp = hist.with_name(hist.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"version": HISTORY_VERSION,
                                   "runs": rows[-HISTORY_MAX_RUNS:]}),
                       encoding="utf-8")
        os.replace(tmp, hist)
    except OSError as e:
        (log or print)(f"WARNING: run history not saved: {e}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _sheet_of(stem):
    """Sheet suffix of a stem ('DWG2' in 'F10126106_A___DWG2'), or None."""
    return sheet_token(stem)


def _rev_of(stem):
    """Revision string of a stem ('A' in 'F10126106_A___DWG2'), or ''."""
    return revision_token(stem)


def _fallback_name(resolved, stem, index=None):
    """Same-drawing NAME for a stem with no extracted entry.

    Same base (and revision, when present) means the same part, so a
    superseded CHK row can reuse its DWG twin's NAME. A CHK is the same
    drawing as its rev twin (exempt from revision matching), but a sheeted
    CHK is still that sheet's content: only a sheetless CHK may reuse a
    cross-sheet donor. Any other sheetless stem must match sheets exactly
    (a plain stem is its own sheet, so a sibling sheet's NAME would be the
    wrong content). Deterministic newest-revision-first donor pick (exact-rev
    match wins, then highest revision rank, then lexical); extracted names
    always win (this only fills gaps).
    """
    base = stem.split("_")[0]
    parts = stem.split("_")
    rev = _rev_of(stem)
    want_sheet = _sheet_of(stem)
    is_chk = "CHK" in parts[1:]
    if index is None:
        index = {}
        for cand in resolved:
            b = cand.split("_")[0]
            index.setdefault(b, []).append(cand)
    cands = []
    for cand in index.get(base, []):
        if cand == stem or not resolved.get(cand):
            continue
        crev = _rev_of(cand)
        if rev != crev and not is_chk:
            continue
        got_sheet = _sheet_of(cand)
        if want_sheet != got_sheet and not (is_chk and want_sheet is None):
            continue
        cands.append((0 if crev == rev else 1,
                        -revision_letter_rank(cand), cand))
    if not cands:
        return ""
    cands.sort()
    return resolved[cands[0][2]]


def _prior_names(path):
    """Stem->NAME read back from the previous workbook's Files sheet.

    Names established by earlier runs (shortened out of folder names, or
    from batches whose context is gone) persist across rebuilds; fresh
    extraction always wins (merged under). Best-effort: a missing, corrupt
    or foreign workbook yields {}.
    """
    out = {}
    if not _OPENPYXL_OK:
        return out
    try:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return out
    try:
        ws = wb["Files"]
        for row in ws.iter_rows(min_row=2, max_col=2, values_only=True):
            stem, name = (row + (None, None))[:2]
            if not stem or not name or name == "-":
                continue
            key = canonical_stem(str(stem))
            if key:
                out.setdefault(key, str(name))
    except Exception:
        # Best-effort: the sheet is parsed lazily, so malformed Files XML
        # surfaces here, outside the load handler above - yield no priors.
        return {}
    finally:
        wb.close()
    return out


def _resolve_names(names_raw, live, extra=()):
    """names_raw + base-stem fallback, for every tree/orphan stem and every key.

    extra: reported-but-unscanned stems (CHK, missing refs) that also deserve
    a family fallback entry. The base-key lookup carries no rev/sheet info,
    so only an unrevisioned sheetless stem (or a sheetless CHK, the same
    drawing as its twin) may reuse it - same rev/sheet rule as
    _fallback_name against an unrevisioned sheetless donor.
    """
    resolved = {}
    stems = set(names_raw) | set(extra)
    for p in live.get("tree", []):
        s = canonical_stem(p.stem)
        if s:
            stems.add(s)
    for p in live.get("orph", []):
        s = canonical_stem(p.stem)
        if s:
            stems.add(s)

    for stem in stems:
        v = names_raw.get(stem) or ""
        if not v:
            parts = stem.split("_")
            rev = _rev_of(stem)
            base_name = names_raw.get(parts[0], "")
            if (base_name and (rev == "" or "CHK" in parts[1:])
                    and _sheet_of(stem) is None):
                v = base_name
        if v:
            resolved[stem] = v
    donors = dict(resolved)
    donor_index = {}
    for cand in donors:
        donor_index.setdefault(cand.split("_")[0], []).append(cand)
    for stem in sorted(stems):
        if stem not in resolved:
            v = _fallback_name(donors, stem, index=donor_index)
            if v:
                resolved[stem] = v
    return resolved



def build_workbook(path, ctx: WorkbookContext, log=None, live=None):
    """Build/refresh the live workbook at `path`; returns it (None without openpyxl).

    `live` is a precomputed `treescan.walk_output_tree` result. The CLI has
    already walked the tree to fill the NAME fallback, so it passes that scan
    here instead of the workbook enumerating the same tree again.

    Context keys read (17): output, run_mode, run_time,
    counters{scanned,roots,copies,cycles,warnings}, missing[(stem,val)...],
    chk[stem...], orphans[stem...], roots[(stem,[used_on])...],
    mismatches[(parent,child,actual)...], used_on_bugs[(parent,child)...],
    titleblock_mismatches[(stem,field,filename,tb)...],
    scanned[(stem,[pages])...], watermarks[(stem,evidence)...],
    report_txt, names{stem/val: NAME}, placement_refused,
    skipped_roots[(stem,n_children)...].
    cli.py maps the run-context key used_on_mismatches -> mismatches and
    used_on_bugs -> used_on_bugs when it calls refresh_from_run.
    """
    if not _OPENPYXL_OK:
        if log:
            log("  WARNING: Excel report skipped (openpyxl is not installed - "
                "install the [excel] extra to get the workbook)")
        return None
    path = Path(path)
    wb = Workbook()
    wb.properties.title = "Fermi PDF Organizer - live report"
    wb.properties.creator = "Fermi PDF Organizer"
    dash = wb.active
    dash.title = "Dashboard"
    missing = wb.create_sheet("Missing")
    chk = wb.create_sheet("CHK")
    scanned_ws = wb.create_sheet("Scanned")
    watermark_ws = wb.create_sheet("Watermark")
    orph = wb.create_sheet("Orphans")
    superseded = wb.create_sheet("Superseded")
    roots_ws = wb.create_sheet("Roots")
    skipped_ws = wb.create_sheet("Skipped roots")
    mism_ws = wb.create_sheet("USED ON check")
    tb_ws = wb.create_sheet("Title block check")
    files = wb.create_sheet("Files")
    hist = wb.create_sheet("Run History")

    counters = ctx.get("counters", {})
    live = live if live is not None else _scan_tree(ctx.get("output", ""))
    mode = str(ctx.get("run_mode", ""))
    # Repair reads the tree it reports on, so its dry run can link. A plain or
    # incremental dry run reads a separate input while the tree is unchanged,
    # so a diagnostic row describes a PDF that the link would not open.
    stale_tree = mode.endswith("DRY-RUN") and not mode.startswith("REPAIR")
    links = _stem_linker(live, ctx.get("output", ""), enabled=not stale_tree)
    # The sheet's primary column is the missing part number, so sort by it
    # first: ordering by the referencing stem put one part's rows in
    # non-adjacent rows and made one download look like several.
    missing_pairs = sorted(set(ctx.get("missing", [])), key=lambda p: (p[1], p[0]))
    # Distinct part numbers, not (parent, ref) pairs: one missing drawing named
    # by three parents is one download, which is the workload the KPI implies.
    missing_count = len({val for _, val in missing_pairs})
    extra = set(ctx.get("chk", [])) | {v for _, v in missing_pairs}
    raw_names = _prior_names(path)
    raw_names.update(ctx.get("names", {}) or {})
    names = _resolve_names(raw_names, live, extra)

    _dash_sheet(dash, ctx, counters, live, missing_pairs, missing_count)
    _missing_sheet(missing, missing_pairs, names)
    _chk_sheet(chk, ctx, names, links)
    _scanned_sheet(scanned_ws, ctx, names, links)
    _watermark_sheet(watermark_ws, ctx, names, links)
    _orphans_sheet(orph, ctx, names, live)
    _superseded_sheet(superseded, live, ctx.get("output", ""))
    _roots_sheet(roots_ws, ctx, names, links)
    _skipped_roots_sheet(skipped_ws, ctx, names, links)
    _mismatch_sheet(mism_ws, ctx, names, links)
    _titleblock_sheet(tb_ws, ctx, names, links)
    _files_sheet(files, ctx, names, live)
    _history_sheet(hist, ctx, counters, missing_pairs, path, log)

    wb.active = 0
    _save_atomic(wb, path)
    return path


def _open_exclusive(path):
    """Create `path` for writing without ever writing through what is there.

    O_CREAT|O_EXCL refuses a link planted at the predictable PID-named
    sibling, so its target is never truncated. The mode keeps the artifact a
    plain data file on POSIX (os.open's default 0o777 would add the execute
    bit). A sibling left by a hard-killed run would otherwise turn every
    later run that reuses that PID into a silent "not updated" warning, so an
    existing name is unlinked (unlink never follows a link) and the create
    retried once; the retry still uses O_EXCL, so a link planted between the
    two calls fails the write rather than being followed.
    """
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        return os.open(path, flags, 0o666)
    except FileExistsError:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return os.open(path, flags, 0o666)


def _save_atomic(wb, path):
    """Write the workbook through an O_EXCL sibling, then rename it into place.

    `wb.save(path)` opens the fixed artifact name in place and follows whatever
    already sits there, so a symlink or hardlink pre-planted in a shared output
    folder is truncated and rewritten with this run's bytes. Every tree
    mutation in fsops refuses a linked target for the same reason; os.replace
    swaps the directory entry instead of writing through the link. The sibling
    is created by `_open_exclusive` and written through the returned handle,
    and the short suffix keeps the transient name inside the OS path limit. A
    failure after the create removes the sibling, and `os.fdopen` failing
    closes the descriptor before that cleanup.
    """
    tmp = path.with_name(f"{path.name}.~{os.getpid()}")
    fd = _open_exclusive(tmp)
    try:
        try:
            f = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with f:
            wb.save(f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ Dashboard
_CARD_SPANS = ((2, 4), (6, 8), (10, 12), (14, 16))     # B:D  F:H  J:L  N:P


def _box(ws, row, c1, c2, value=None, font=None, fill=None, align=None,
         border=None):
    """Merge c1..c2 on one row; style every cell so the block renders solid."""
    for cc in range(c1, c2 + 1):
        cell = ws.cell(row=row, column=cc)
        if fill:
            cell.fill = fill
        if border:
            cell.border = border
    ws.merge_cells(start_row=row, start_column=c1, end_row=row, end_column=c2)
    a = ws.cell(row=row, column=c1)
    a.value = _clean(value)
    _inert_text(a)
    if font:
        a.font = font
    if align:
        a.alignment = align
    return a


def _card(ws, row, span, label, value, palette, caption, target):
    c1, c2 = span
    p = PAL[palette]
    edge = Side(style="thick", color=p["accent"])
    fill = _solid(p["fill"])
    left = Border(left=edge)
    _box(ws, row, c1, c2, label, _font(8, True, MUTED), fill,
         Alignment(horizontal="left", vertical="center", wrap_text=True, indent=1), left)
    value_cell = _box(ws, row + 1, c1, c2, value, _font(24, True, p["text"]), fill,
                      Alignment(horizontal="left", vertical="center", indent=1), left)
    # A merged card puts the number alone in its cell row; give assistive
    # technology (and the formula bar) the metric name alongside it.
    value_cell.comment = Comment(f"{label}  ({caption})", "fermi-organize")
    cap = _box(ws, row + 2, c1, c2, caption, _font(9, False, MUTED), fill,
               Alignment(horizontal="left", vertical="center", indent=1), left)
    if target:
        _link(cap, target)
    ws.row_dimensions[row].height = 30
    ws.row_dimensions[row + 1].height = 40
    ws.row_dimensions[row + 2].height = 20


def _dash_sheet(dash, ctx, counters, live, missing_pairs, missing_count):
    dash.sheet_view.showGridLines = False
    dash.sheet_properties.tabColor = DARK
    dash.sheet_view.zoomScale = 100
    _page_setup(dash)
    dash.page_setup.fitToHeight = 1  # dashboard prints as a single page
    widths = {"A": 2, "E": 2, "I": 2, "M": 2, "Q": 2}
    for col in "BCDFGHJKLNOP":
        widths[col] = 9.5
    for col, w in widths.items():
        dash.column_dimensions[col].width = w

    # ---- title block
    dash.row_dimensions[1].height = 10
    dash.row_dimensions[2].height = 34
    _box(dash, 2, 2, 16, "Fermi PDF Organizer", _font(22, True, DARK),
         None, Alignment(horizontal="left", vertical="center"))
    mode = str(ctx.get("run_mode", ""))
    sub = f"Live status  \u00b7  last run {ctx.get('run_time', '')}  \u00b7  {mode}"
    _box(dash, 3, 2, 16, sub, _font(10, False, MUTED), None,
         Alignment(horizontal="left", vertical="center"))
    dash.row_dimensions[3].height = 20
    dash.row_dimensions[4].height = 10

    sup_n, orph_n = len(live["sup"]), len(live["orph"])
    chk_n = len(set(ctx.get("chk", [])))
    warn = counters.get("warnings", "-")
    cyc = counters.get("cycles", 0)
    cards = [
        ("PDF FILES IN TREE (LIVE)", len(live["tree"]), "green", "Open Files \u2192", "Files"),
        ("ROOTS (LAST RUN)", counters.get("roots", "-"), "green", "Open Roots \u2192", "Roots"),
        ("MISSING - DOWNLOAD FROM TEAMCENTER", missing_count,
         "red" if missing_pairs else "green", "Open Missing \u2192", "Missing"),
        ("CHK UNAPPROVED", chk_n, "amber" if chk_n else "green", "Open CHK \u2192", "CHK"),
        # Live disk count, like the Files and Superseded cards: the sheet lists
        # this run's orphans, so the label says LIVE rather than claiming the
        # two numbers describe the same set.
        ("ORPHANS PARKED (LIVE)", orph_n, "orange" if orph_n else "green",
         "Open Orphans \u2192", "Orphans"),
        ("SUPERSEDED REVISIONS (LIVE)", sup_n, "grey", "Open Superseded \u2192", "Superseded"),
        ("EXTRACTION WARNINGS (LAST RUN)", warn,
         "amber" if isinstance(warn, int) and warn else "green", "Details in report .txt", None),
        ("CYCLES BROKEN (LAST RUN)", cyc, "green" if not cyc else "amber",
         "Cycles are cut automatically", None),
    ]
    for i, (label, val, pal, cap, sheet) in enumerate(cards):
        row = 5 + (i // 4) * 4
        _card(dash, row, _CARD_SPANS[i % 4], label, val, pal, cap,
              f"#'{sheet}'!A1" if sheet else None)
    # Cards occupy rows 5..(5 + 4*(rows-1) + 2); the block below starts after the
    # following spacer row. Derive it instead of hardcoding 13, so a 9th card
    # cannot land on the section header.
    card_rows = (len(cards) + 3) // 4
    dash.row_dimensions[8].height = 12
    dash.row_dimensions[12].height = 14

    # ---- needs attention
    # Two tiers: "action" categories have an explicit Download/Replace step;
    # everything else with a non-zero count is worth a look.
    # (label, count, palette, sheet, is_action)
    skipped = ctx.get("skipped_roots") or []
    # Partial skips set placement_refused too: count the skipped roots, not 1.
    refused_n = len(skipped) if skipped else (1 if ctx.get("placement_refused") else 0)
    items = [
        # Partial skips land on the Skipped roots sheet, which lists each root
        # the cap dropped; a name-plan refusal has none, so its row stays plain.
        ("Placement refused", refused_n, "red",
         "Skipped roots" if skipped else None, True),
        ("Missing parts", missing_count, "red", "Missing", True),
        ("CHK unapproved", chk_n, "amber", "CHK", True),
        ("Orphans parked (live)", orph_n, "orange", "Orphans", False),
        ("Watermarked PDFs", len(ctx.get("watermarks", [])), "amber", "Watermark", False),
        ("Scanned PDFs (OCR)", len(ctx.get("scanned", [])), "blue", "Scanned", False),
        ("USED ON check", len(ctx.get("mismatches", [])) + len(ctx.get("used_on_bugs", [])),
         "amber", "USED ON check", False),
        ("Title block check", len(ctx.get("titleblock_mismatches", [])), "amber",
         "Title block check", False),
    ]
    todo = sum(1 for _, n, _, _, _ in items if n)
    act = sum(1 for _, n, _, _, a in items if n and a)
    rev = todo - act
    r = 5 + 4 * card_rows
    _box(dash, r, 2, 16, "NEEDS ATTENTION", _font(11, True, DARK), None,
         Alignment(horizontal="left", vertical="center"),
         Border(bottom=Side(style="medium", color=DARK)))
    dash.row_dimensions[r].height = 26
    ok = todo == 0
    n_items = len(items)
    if ok:
        banner = "\u2713  All clear - nothing needs review"
    elif act and rev:
        banner = (f"\u26a0  Action needed: {act} \u00b7 Worth a look: {rev} "
                  f"(of {n_items} categories)")
    elif act:
        banner = f"\u26a0  Action needed: {act} (of {n_items} categories)"
    else:
        banner = f"\u26a0  Worth a look: {rev} (of {n_items} categories)"
    bpal = "green" if ok else ("red" if act else "amber")
    _box(dash, r + 1, 2, 16, banner,
         _font(11, True, PAL[bpal]["text"]),
         _solid(PAL[bpal]["fill"]),
         Alignment(horizontal="left", vertical="center", indent=1))
    dash.row_dimensions[r + 1].height = 30
    dash.row_dimensions[r + 2].height = 8

    h = r + 3
    for (c1, c2), text, horiz in (((2, 4), "Category", "left"), ((6, 8), "Count", "center"),
                                  ((10, 12), "Status", "center"), ((14, 16), "Go to", "left")):
        _box(dash, h, c1, c2, text, _font(9, True, WHITE), _solid(DARK),
             Alignment(horizontal=horiz, vertical="center", indent=1 if horiz == "left" else 0))
    dash.row_dimensions[h].height = 24
    first = h + 1
    for k, (label, n, _pal, sheet, action) in enumerate(items):
        rr = first + k
        stripe = _solid(STRIPE if k % 2 else WHITE)
        dash.row_dimensions[rr].height = 22
        _box(dash, rr, 2, 4, label, _font(10, True, INK), stripe,
             Alignment(horizontal="left", vertical="center", indent=1), ROW_BORDER)
        cnt = _box(dash, rr, 6, 8, n, _font(11, True, INK), stripe,
                   Alignment(horizontal="center", vertical="center"), ROW_BORDER)
        cnt.number_format = "#,##0"
        is_action = bool(n) and action
        # Colour by the status WORD, not the category palette: "Review" is
        # amber in the COLOR GUIDE, so an Orphans row must not render orange
        # and a Scanned row must not render blue under the same word.
        st_pal = "red" if is_action else ("amber" if n else "green")
        st = _box(dash, rr, 10, 12,
                  "Action" if is_action else ("Review" if n else "OK"),
                  None, None, None, None)
        for cc in range(10, 13):
            dash.cell(row=rr, column=cc).fill = _solid(PAL[st_pal]["fill"])
        _pill(st, st_pal)
        go = _box(dash, rr, 14, 16, f"Open {sheet} \u2192" if sheet else "",
                  None, stripe,
                  Alignment(horizontal="left", vertical="center", indent=1), ROW_BORDER)
        if sheet:
            _link(go, f"#'{sheet}'!A1")
    last = first + len(items) - 1

    # ---- chart (native, editable in Excel)
    ch = BarChart()
    ch.type = "bar"
    ch.style = 10
    ch.title = "Items needing review"
    ch.legend = None
    ch.height, ch.width = 7.5, 24
    ch.y_axis.majorGridlines = None
    ch.x_axis.delete = False
    ch.y_axis.delete = True            # data labels carry the values
    ch.x_axis.scaling.orientation = "maxMin"
    ch.add_data(Reference(dash, min_col=6, min_row=first, max_row=last), titles_from_data=False)
    ch.set_categories(Reference(dash, min_col=2, min_row=first, max_row=last))
    series = ch.series[0]
    series.graphicalProperties.solidFill = PAL["blue"]["accent"]
    for idx, (_, n, pal, _, _) in enumerate(items):
        pt = DataPoint(idx=idx)
        pt.graphicalProperties.solidFill = PAL[pal if n else "green"]["accent"]
        series.dPt.append(pt)
    ch.dataLabels = DataLabelList()
    ch.dataLabels.showVal = True
    ch.dataLabels.showSerName = ch.dataLabels.showCatName = ch.dataLabels.showLegendKey = False
    dash.add_chart(ch, f"B{last + 3}")

    # ---- footer: legend + provenance
    f = last + 3 + 17
    _box(dash, f, 2, 16, "COLOR GUIDE", _font(9, True, MUTED), None,
         Alignment(horizontal="left", vertical="center"))
    legend = (("red", "Action required"), ("amber", "Review"), ("orange", "Parked"),
              ("grey", "Archived"), ("green", "OK / active"), ("blue", "Info"))
    spans = ((2, 3), (4, 5), (6, 7), (8, 9), (10, 12), (13, 16))
    for (c1, c2), (pal, text) in zip(spans, legend, strict=False):
        for cc in range(c1, c2 + 1):
            dash.cell(row=f + 1, column=cc).fill = _solid(PAL[pal]["fill"])
        _pill(_box(dash, f + 1, c1, c2, text, None, None, None, None), pal)
    dash.row_dimensions[f + 1].height = 22
    out = ctx.get("output", "")
    rep = ctx.get("report_txt", "")
    note = f"Output: {out}" + (f"   \u00b7   Report: {rep}" if rep else "")
    note_cell = _box(dash, f + 3, 2, 16, note, _font(9, False, MUTED, italic=True), None,
                     Alignment(horizontal="left", vertical="center", wrap_text=True))
    # The report sits in the workbook's own folder and every remediation line
    # defers to it, so link it whenever it resolves. Display text stays the
    # basename, so the note reads the same as before.
    if rep:
        try:
            target = Path(out) / rep
            # Relative, like every other drawing link: it resolves against the
            # workbook's own folder and stays short, while the absolute
            # file:/// URI percent-encodes spaces and crosses the 255-char
            # limit on a deep output path - exactly where the note matters.
            uri = _file_link(target, out) if target.is_file() else None
        except (ValueError, OSError):
            uri = None
        if uri and len(uri) <= 255:
            note_cell.hyperlink = uri
            note_cell.font = _font(9, False, NAVY, italic=True, underline="single")
    _box(dash, f + 4, 2, 16,
         "Rebuilt after every run. Counts for Files / Orphans / Superseded come from a "
         "live disk scan at that moment; all other figures are from the last run.",
         _font(9, False, MUTED, italic=True), None,
         Alignment(horizontal="left", vertical="center", wrap_text=True))
    dash.row_dimensions[f + 4].height = 28


# ----------------------------------------------------------------- list sheets
def _missing_sheet(missing, missing_pairs, names):
    rows = [[val, names.get(val, "") or "-", stem, "Download approved DWG from Teamcenter"]
            for stem, val in missing_pairs]
    _table(missing, ["Missing FERMI#", "Name", "Referenced by drawing", "Action"],
           (22, 38, 30, 42), rows, tab="red",
           empty="No missing parts - every referenced drawing is in the folder",
           note=("About this sheet",
                 "Part numbers referenced by a parent's BOM that have no PDF in the input "
                 "folder. Download the approved DWG from Teamcenter and rerun "
                 "(incremental is enough).", "red"))


def _chk_sheet(chk, ctx, names, link):
    rows = [[s, names.get(s, "") or "-", "Unapproved",
             "Replace with approved DWG from Teamcenter"]
            for s in sorted(set(ctx.get("chk", [])))]
    _table(chk, ["Stem (current file)", "Name", "Status", "Action"],
           (30, 38, 16, 48), rows, tab="amber", pills={3: "amber"},
           aligns=["left", "left", "center", "left"],
           link_cols={1: link},
           empty="No unapproved CHK drawings",
           note=("About this sheet",
                 "CHK drawings are unapproved check prints. When the approved DWG arrives "
                 "in an input folder it supersedes the CHK automatically.", "amber"))


def _scanned_sheet(scanned_ws, ctx, names, link):
    data = ctx.get("scanned", [])  # [(stem, [pages]), ...]
    rows = []
    for stem, pages in sorted(data, key=lambda t: t[0]):
        pages_txt = (", ".join(str(p) for p in pages)
                     if isinstance(pages, (list, tuple)) else str(pages))
        rows.append([stem, names.get(stem, "") or "-", pages_txt])
    _table(scanned_ws, ["Stem (scanned PDF)", "Name", "OCR page(s)"], (30, 44, 18), rows,
           tab="blue", aligns=["left", "left", "center"],
           link_cols={1: link},
           empty="No scanned (image-only) PDFs",
           note=("About this sheet",
                 "Image-only (scanned) PDFs whose text was read via OCR. OCR is "
                 "best-effort: verify the BOM of these drawings by eye.", "blue"))


def _watermark_sheet(watermark_ws, ctx, names, link):
    data = ctx.get("watermarks", [])  # [(stem, evidence), ...]
    rows = [[stem, names.get(stem, "") or "-", evidence or "-"]
            for stem, evidence in sorted(data, key=lambda t: t[0])]
    _table(watermark_ws, ["Stem (watermarked PDF)", "Name", "Evidence"], (30, 40, 52), rows,
           tab="amber", link_cols={1: link},
           empty="No watermarked PDFs detected",
           note=("About this sheet",
                 "Best-effort detection: watermark layer, transparent/diagonal/light "
                 "large text, or a watermark keyword.", "amber"))


def _orphans_sheet(orph, ctx, names, live=None):
    paths = {}
    for p in (live or {}).get("orph", []):
        paths[canonical_stem(p.stem) or p.stem.upper()] = p
    stems = sorted(ctx.get("orphans", []))
    # A full dry run copies nothing, so claiming these are "Parked" under
    # _orphans/ describes files that do not exist. Say what would happen
    # instead. Incremental and repair feed _live_orphan_stems() - copies that
    # are already in the tree - so only the bare "DRY-RUN" label is a plan;
    # their labels end in ")", which an endswith("DRY-RUN") test would miss
    # just as this equality does, so the intent is stated instead of inferred.
    dry = str(ctx.get("run_mode", "")) == "DRY-RUN"
    status = "Planned" if dry else "Parked"
    row_note = ("Dry run: nothing copied - would be parked in _orphans/"
                if dry else
                "Parent drawing not seen so far - adopted into tree once it arrives")
    rows = [[s, names.get(s, "") or "-", status, row_note] for s in stems]
    _table(orph, ["Stem (current file)", "Name", "Status", "Note"], (30, 38, 14, 60), rows,
           tab="orange", pills={3: "blue" if dry else "orange"},
           aligns=["left", "left", "center", "left"],
           # A Planned row names a copy this run would write; a live orphan of
           # the same stem is a different file, so the row stays plain rather
           # than opening a PDF the row does not describe.
           link_first=lambda i, row: None if dry else
           (_file_link(paths[row[0]], ctx.get("output", ""))
            if row[0] in paths else None),
           empty="No orphans - every part has a parent",
           note=("About this sheet",
                 ("A dry run copies nothing: these are the PDFs that would be parked "
                  "under _orphans/ for a later incremental run to adopt."
                  if dry else
                  "Orphans are stored under _orphans/ so a future incremental run can "
                  "adopt them when their parent appears. Click a stem to open its PDF."),
                 "orange"))


def _superseded_sheet(superseded, live, output):
    ordered = sorted(live["sup"], key=lambda q: q.name.lower())
    rows = []
    for p in ordered:
        stem = canonical_stem(p.stem) or p.stem.upper()
        rows.append([p.name, stem.split("_")[0], "Archived",
                     "older revision / unapproved CHK / superseded in place"])
    _table(superseded, ["File in _superseded/", "Base", "Status", "Note"], (44, 18, 14, 52),
           rows, tab="grey", pills={3: "grey"}, aligns=["left", "left", "center", "left"],
           link_first=lambda i, row: _file_link(ordered[i], output),
           empty="Nothing superseded yet",
           note=("About this sheet",
                 "Older revisions, unapproved CHK prints and in-place superseded "
                 "copies are archived here, never deleted. Click a name to open.", "grey"))


def _roots_sheet(roots_ws, ctx, names, link):
    data = ctx.get("roots", [])  # [(stem, [used_on...]), ...]
    rows = [[stem, names.get(stem, ""), ", ".join(sorted(set(used))) or "-"]
            for stem, used in sorted(data, key=lambda t: t[0])]
    _table(roots_ws, ["Root drawing", "Name", "USED ON (parent drawings if any)"],
           (26, 40, 60), rows, tab="green",
           link_cols={1: link},
           empty="No root assemblies in this run",
           note=("About this sheet",
                 "Top-level assemblies of the tree. USED ON files belong to parent "
                 "assemblies - download them from Teamcenter if not already in the tree "
                 "(check the Files sheet).", "green"))


def _skipped_roots_sheet(ws, ctx, names, link):
    """Roots the fan-out cap refused: the dashboard count, made clickable.

    ctx['skipped_roots'] is [(stem, planned_copies)]. It is read elsewhere only
    for the refused count, so before this sheet the highest-severity dashboard
    row named a number with nothing behind it and the roots existed only in
    the .txt report.
    """
    data = ctx.get("skipped_roots") or []
    rows = [[stem, names.get(stem, ""), planned]
            for stem, planned in sorted(data, key=lambda t: t[0])]
    _table(ws, ["Root drawing", "Name", "Planned copies (subtree)"],
           (26, 40, 26), rows, tab="amber", aligns=["left", "left", "center"],
           link_cols={1: link},
           empty="No roots were skipped this run",
           note=("About this sheet",
                 "Root assemblies dropped because the plan's copy count "
                 "(MAX_PLANNED_COPIES) was exceeded. Nothing under them was "
                 "placed, and their exclusive children are listed under Unplaced "
                 "PDFs in the .txt report. Review the BOM graph or raise the cap.",
                 "amber"))


def _mismatch_sheet(mism_ws, ctx, names, link):
    mism_data = ctx.get("mismatches", [])  # [(parent, child, actual_list|str), ...]
    bug_data = ctx.get("used_on_bugs", [])  # [(parent, child), ...]
    rows = []
    for pstem, cstem, actual in mism_data:
        if isinstance(actual, (list, tuple)):
            actual = ", ".join(actual) if actual else "none"
        rows.append([pstem, names.get(pstem, ""), cstem, names.get(cstem, ""), actual or "-"])
    ncols = _table(mism_ws, ["Parent drawing", "Parent name", "Child part", "Child name",
                             "Child USED ON (actual)"], (26, 40, 26, 40, 44), rows,
                   tab="amber",
                   link_cols={1: link, 3: link},
                   empty="No BOM / USED ON mismatches",
                   note=("About this sheet",
                         "Top table: the parent's BOM lists a part but that part's USED ON "
                         "omits the parent - verify the USED ON number.\n\nLower table "
                         "(USED ON BUGS): a child's USED ON names a parent whose BOM does "
                         "not list it. BOM is the only source of truth, so these are data "
                         "bugs, not placement edges.", "amber"))
    table1_rows = len(mism_data) if mism_data else 1
    base = table1_rows + 4
    sec = mism_ws.cell(row=base, column=1, value=f"USED ON BUGS ({len(bug_data)})")
    _inert_text(sec)
    sec.font = _font(12, True, DARK)
    mism_ws.row_dimensions[base].height = 26
    _cell = mism_ws.cell(row=base + 1, column=1,
                         value="Child USED ON lists a parent that the parent's BOM does not list "
                               "- fix the USED ON number.")
    _inert_text(_cell)
    _cell.font = _font(9, False, MUTED, italic=True)
    sub = base + 2
    # Same header fill as every other table (_table/_hdr use DARK): the sub-table
    # was NAVY, so one sheet showed two differently-coloured tables. It stays a
    # sub-table rather than its own sheet because Excel allows one AutoFilter
    # per worksheet and the sheet's filter already covers the top table.
    for ci, text in enumerate(("Parent drawing", "Parent name", "Child part", "Child name"),
                              start=1):
        c = mism_ws.cell(row=sub, column=ci, value=text)
        _inert_text(c)
        c.font = _font(10, True, WHITE)
        c.fill = _solid(DARK)
        c.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    mism_ws.row_dimensions[sub].height = 24
    if not bug_data:
        mism_ws.merge_cells(start_row=sub + 1, start_column=1, end_row=sub + 1, end_column=4)
        c = mism_ws.cell(row=sub + 1, column=1, value="\u2713  No USED ON bugs")
        _inert_text(c)
        c.font = _font(10, True, PAL["green"]["text"])
        c.fill = _solid(PAL["green"]["fill"])
        c.alignment = Alignment(horizontal="center", vertical="center")
    for i, (pstem, cstem) in enumerate(bug_data):
        r = sub + 1 + i
        vals = (pstem, names.get(pstem, ""), cstem, names.get(cstem, ""))
        mism_ws.row_dimensions[r].height = ROW_H
        for ci, v in enumerate(vals, start=1):
            c = mism_ws.cell(row=r, column=ci, value=_clean(v))
            _inert_text(c)
            c.fill = _solid(STRIPE if i % 2 else WHITE)
            c.border = ROW_BORDER
            c.font = _font(10, ci == 1, INK)
            c.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        for ci, stem in ((1, pstem), (3, cstem)):
            target = link(stem)
            if target:
                _link(mism_ws.cell(row=r, column=ci), target, bold=True)
    return ncols


def _titleblock_sheet(tb_ws, ctx, names, link):
    data = ctx.get("titleblock_mismatches", [])  # [(stem, field, filename, tb)]
    rows = [[stem, names.get(stem, "") or "-", field, fval, tval]
            for stem, field, fval, tval in sorted(data, key=lambda t: t[0])]
    _table(tb_ws, ["Stem (current file)", "Name", "Field", "In filename", "In title block"],
           (30, 34, 12, 26, 26), rows, tab="amber",
           link_cols={1: link},
           aligns=["left", "left", "center", "left", "left"],
           empty="Every filename agrees with its title block",
           note=("About this sheet",
                 "The filename disagrees with the drawing's own title block - verify the "
                 "filename or re-download from Teamcenter.", "amber"))


def _files_sheet(files, ctx, names, live):
    chk_set = set(ctx.get("chk", []))
    out = ctx.get("output", "")
    rows, paths = [], []

    def add(p, status):
        stem = canonical_stem(p.stem) or p.stem.upper()
        rev = _rev_of(stem) or "-"
        rows.append([stem, names.get(stem, "") or "-", rev, status,
                     str(Path(_rel(p, out)).parent)])
        paths.append(p)

    for p in sorted(live["tree"], key=lambda q: str(q).lower()):
        stem = canonical_stem(p.stem) or p.stem.upper()
        add(p, "CHK (unapproved)" if stem in chk_set else "Active")
    pal = {"Active": "green", "CHK (unapproved)": "amber"}
    _table(files, ["Drawing (stem)", "Name", "Revision", "Status", "Folder (relative to output)"],
           (26, 40, 10, 20, 60), rows, tab="blue",
           aligns=["left", "left", "center", "center", "left"],
           pills={4: lambda row: pal[row[3]]},
           link_first=lambda i, row: _file_link(paths[i], out),
           empty="No PDFs in the output tree yet", max_width=110,
           note=("About this sheet",
                 "Live scan of the organized tree (parked orphans live on the "
                 "Orphans sheet). Click a drawing to open its PDF; use the "
                 "filter arrows to slice by status or revision.", "blue"))


def _history_sheet(hist, ctx, counters, missing_pairs, path, log):
    entry = [str(ctx.get("run_time", "")), str(ctx.get("run_mode", "")),
             counters.get("scanned", 0), counters.get("copies", 0),
             len({val for _, val in missing_pairs}), len(set(ctx.get("chk", []))),
             len(ctx.get("orphans", [])), ctx.get("report_txt", "")]
    hist_rows = _load_history(path, log) + [entry]
    _save_history(path, hist_rows, log)
    rows = [list(r) for r in reversed(hist_rows[-HISTORY_MAX_RUNS:])]
    n = len(rows)
    trend = (" The trend chart appears from your second run." if n < 2 else "")
    _table(hist, ["Run time", "Mode", "PDFs scanned", "Copies", "Missing", "CHK",
                  "Orphans", "Report (txt)"], (20, 16, 14, 11, 11, 9, 11, 46), rows,
           tab="blue",
           aligns=["left", "center", "center", "center", "center", "center", "center", "left"],
           empty="No runs recorded yet",
           note=("About this sheet",
                 "One row per run, newest first (last 200 kept in a sidecar .history.json "
                 "next to this workbook). The chart shows how the open items trend."
                 + trend, "blue"))
    if n:
        grey = PAL["grey"]
        green = PAL["green"]
        hist.conditional_formatting.add(
            f"B2:B{n + 1}", FormulaRule(
                formula=['ISNUMBER(SEARCH("DRY",B2))'],
                fill=PatternFill(start_color=grey["fill"], end_color=grey["fill"], fill_type="solid"),
                font=Font(name=FONT, bold=True, color=grey["text"])))
        hist.conditional_formatting.add(
            f"B2:B{n + 1}", FormulaRule(
                formula=['ISNUMBER(SEARCH("EXEC",B2))'],
                fill=PatternFill(start_color=green["fill"], end_color=green["fill"], fill_type="solid"),
                font=Font(name=FONT, bold=True, color=green["text"])))
        hist.conditional_formatting.add(
            f"D2:D{n + 1}", DataBarRule(start_type="num", start_value=0, end_type="max",
                                        color="93C5FD", showValue=True))
    if n >= 2:
        lc = LineChart()
        lc.title = "Open items per run"
        lc.height, lc.width = 7.5, 18
        lc.y_axis.majorGridlines = None
        lc.x_axis.delete = False
        lc.y_axis.delete = False
        lc.x_axis.scaling.orientation = "maxMin"   # rows are newest-first
        lc.y_axis.crosses = "max"                  # keep the value axis on the left
        for col, pal in ((5, "red"), (6, "amber"), (7, "orange")):
            lc.add_data(Reference(hist, min_col=col, min_row=1, max_row=min(n, 30) + 1),
                        titles_from_data=True)
            s = lc.series[-1]
            s.graphicalProperties.line.solidFill = PAL[pal]["accent"]
            s.graphicalProperties.line.width = 22000
            s.smooth = False
        lc.set_categories(Reference(hist, min_col=1, min_row=2, max_row=min(n, 30) + 1))
        hist.add_chart(lc, "J11")


def refresh_from_run(output, run_mode, run_time, counters, missing, chk,
                     orphans, report_txt, names=None, roots=None, mismatches=None,
                     used_on_bugs=None, titleblock_mismatches=None, scanned=None,
                     watermarks=None, log=None, placement_refused=False,
                     skipped_roots=None, live=None):
    """Called by the organizer after every run (execute AND dry-run).

    A first dry-run into a fresh --output gets that folder created up front
    (the run lock lives inside it); this function still creates it for a
    library caller that took no lock (report-only).
    `live` is a `treescan.walk_output_tree` result the caller already took;
    None makes the workbook scan the tree itself.
    """
    outdir = Path(output)
    outdir.mkdir(parents=True, exist_ok=True)
    xlsx = os.path.join(str(outdir), "organize_fermi_report.xlsx")
    ctx: WorkbookContext = {
        "output": str(output),
        "run_mode": run_mode,
        "run_time": run_time,
        "counters": counters,
        "missing": missing,
        "chk": chk,
        "orphans": orphans,
        "roots": roots or [],
        "mismatches": mismatches or [],
        "used_on_bugs": used_on_bugs or [],
        "titleblock_mismatches": titleblock_mismatches or [],
        "scanned": scanned or [],
        "watermarks": watermarks or [],
        "report_txt": os.path.basename(report_txt or ""),
        "names": names or {},
        "placement_refused": placement_refused,
        "skipped_roots": skipped_roots or [],
    }
    return build_workbook(xlsx, ctx, log=log, live=live)
