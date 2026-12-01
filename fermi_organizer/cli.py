"""CLI entry point for the Fermi PDF organizer (split-layout version)."""
import argparse
import os
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path

from .config import MAX_JOBS, OCR_SECURITY_FLOOR
from .extraction import OCR, resolve_jobs
from .fsops import (
    LockLostError,
    RunLockedError,
    abandon_run_lock,
    release_run_lock,
    run_lock_lost,
)
from .report_glue import names_from_tree
from .runmodes import (
    NoPDFsFoundError,
    RunContext,
    run_full,
    run_incremental,
    run_repair,
)
from .treescan import walk_output_tree


_LOG_CTRL_RE = re.compile(
    "[\x00-\x08\x0a-\x1f\x7f-\x9f؜‎‏"
    "\u2028\u2029\u202a-\u202e\u2066-\u206f]")


def _jobs_arg(raw):
    """argparse type for --jobs: an int in 0..MAX_JOBS.

    0 keeps its meaning (auto = CPU count) and 1 stays serial. A value above
    the ceiling is a usage error rather than a silent clamp: a dropped decimal
    point ('--jobs 1000000000') is a typo the operator wants to see.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0 (0 = auto, 1 = serial)")
    if value > MAX_JOBS:
        raise argparse.ArgumentTypeError(f"must be <= {MAX_JOBS}")
    return value


def build_parser():
    """Build and return the argparse parser for the Fermi PDF organizer CLI."""
    parser = argparse.ArgumentParser(
        prog="organize_fermi_pdfs.py",
        description="Organize Fermi lab PDF drawings into nested folders based on BOM tables."
    )
    parser.add_argument("folder", help="Folder containing Fermi PDF drawings; with --repair, "
                                      "the output tree to repair")
    parser.add_argument("--output", help="Output folder for organized structure; use an isolated "
                                "folder such as \"<input>/Output\" for repeat runs (default: same as input)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the plan without copying drawings; report + .xlsx are still "
                             "written (a missing --output folder is created for the workbook only)")
    parser.add_argument("--incremental", action="store_true",
                        help="Process only stems not already in the output tree plus stored "
                             "_orphans/ (input scan is recursive); existing subfolders stay put "
                             "except supersede swaps and parent-adoption moves")
    parser.add_argument("--repair", action="store_true",
                        help="Re-apply the current decisions to an existing output tree given as "
                             "FOLDER: rename folders, re-home misplaced ones, adopt wrongly parked "
                             "_orphans/, promote wrongly archived _superseded/ revisions, drop "
                             "verified duplicates. Places nothing new; reads no source folder")
    parser.add_argument("--no-ocr", action="store_true", help="Disable OCR fallback for scanned (image-only) PDFs")
    parser.add_argument("--jobs", type=_jobs_arg, default=0,
                        help=f"Parallel extraction workers (0=auto = CPU count, 1=serial, "
                             f"max {MAX_JOBS})")
    parser.add_argument("--rekey-titleblock", action="store_true",
                        help="Trust the title block over the filename: re-key a misnamed text PDF to its "
                             "title-block drawing number (only when that drawing is not already present)")
    return parser


def _ocr_version_tuple(version):
    """(major, minor, patch) from `version`; () when it is not X.Y.Z."""
    parts = re.findall(r"\d+", version or "")[:3]
    return tuple(int(p) for p in parts) if len(parts) == 3 else ()


# First release containing every advisory batch recorded in
# THIRD_PARTY_NOTICES.md: the 2026-08 model-file deserialization fixes, and
# the 2026-11-26 batch (mostly image-triggered). The CLI's own OCR calls are
# subprocess-bounded, so a floor below this only warns here; the separate
# in-process get_textpage_ocr pass is refused outright by extraction
# (config.OCR_SECURITY_FLOOR is the single definition both read).
_OCR_SECURITY_FLOOR = OCR_SECURITY_FLOOR


def _log_ocr_startup(log):
    if OCR.enabled and OCR.ensure_tesseract():
        major = int(OCR.version.split(".")[0]) if OCR.version else None
        ver_txt = f", v{OCR.version}" if OCR.version else ""
        log(f"OCR: enabled (tesseract: {OCR.tesseract_path}{ver_txt})")
        detected = _ocr_version_tuple(OCR.version)
        if major is not None and major < 5:
            log(f"OCR: WARNING: tesseract v{major} is older than v5; "
                "scanned-page accuracy may suffer")
        elif detected and detected < _OCR_SECURITY_FLOOR:
            # Name the floor, not a batch: the advisory list changes with
            # every release and a CVE range embedded here goes stale.
            log(f"OCR: WARNING: tesseract v{OCR.version} is older than "
                "v5.5.5; it carries known Tesseract security advisories "
                "(see THIRD_PARTY_NOTICES.md)")
    else:
        reason = OCR.reason or "tesseract not found"
        log("OCR: disabled" if not OCR.enabled else
            f"OCR: unavailable ({reason}; text layers are still parsed, even on "
            "a page short enough to be routed to OCR, but content that exists "
            "only as an image cannot be read - such a sheet's NAME and parts "
            "list are missed, and it is placed only when a readable parent's "
            "parts list names it)")


def run_mode_label(dry_run, incremental=False, repair=False):
    """Return the short mode label for logging/workbook based on run flags."""
    if repair:
        return "REPAIR (DRY-RUN)" if dry_run else "REPAIR"
    if incremental:
        return "INCREMENTAL (DRY-RUN)" if dry_run else "INCREMENTAL"
    return "DRY-RUN" if dry_run else "EXECUTE"


def _refresh_workbook(ctx: RunContext, output, report_path, run_time, dry_run, incremental, log,
                      repair=False):
    try:
        import fermi_report_xlsx as fx
    except ImportError as e:
        log(f"  WARNING: Excel report skipped (module unavailable: {e})")
        return
    try:
        names = dict(ctx["names"])
        # One walk of the output tree, shared with the workbook below: the
        # folder names for this fallback and the PDF lists for its sheets come
        # from the same unchanged tree.
        live = walk_output_tree(output)
        for base, name in names_from_tree(output, dirs=live["dirs"]).items():
            names.setdefault(base, name)
        # Explicit remap: RunContext uses used_on_mismatches, refresh_from_run wants mismatches.
        mismatches: list[tuple[str, str, list[str]]] = ctx["used_on_mismatches"]
        xlsx = fx.refresh_from_run(
            output=str(output), run_mode=run_mode_label(dry_run, incremental, repair),
            run_time=run_time, counters=ctx["counters"], missing=ctx["missing"],
            chk=ctx["chk"], orphans=ctx["orphans"],
            report_txt=report_path if output.is_dir() else None,
            names=names, roots=ctx["roots"],
            mismatches=mismatches,
            used_on_bugs=ctx["used_on_bugs"],
            titleblock_mismatches=ctx["titleblock_mismatches"],
            scanned=ctx["scanned"], watermarks=ctx["watermarks"], log=log,
            placement_refused=ctx.get("placement_refused", False),
            skipped_roots=ctx.get("skipped_roots", []), live=live)
        if xlsx:
            log(f"  Excel report saved to: {xlsx}")
    except Exception as e:
        log(f"  WARNING: Excel report not updated: {type(e).__name__}: {e}")
        for line in traceback.format_exc().rstrip().splitlines():
            log(f"    {line}")


def _parse_args(argv=None):
    """(parser, parsed args). parser is returned so flag conflicts can
    call parser.error and keep argparse's usage text."""
    parser = build_parser()
    return parser, parser.parse_args(argv)


def _expand_user(value):
    """Expanded, resolved Path for a CLI path argument.

    A `~user` spelling whose home cannot be resolved raises RuntimeError on
    POSIX; that is a bad path like any other, so it exits 1 with the usual
    refusal rather than a traceback.
    """
    try:
        return Path(value).expanduser().resolve()
    except RuntimeError as e:
        print(f"ERROR: cannot resolve {value!r}: {e}", file=sys.stderr)
        sys.exit(1)


def _resolve_folders(parser, args):
    """Validated (folder, output); exits 1 on a bad path, usage error on a
    contradictory flag combination."""
    folder = _expand_user(args.folder)
    if not folder.is_dir():
        print(f"ERROR: not a directory: {folder}", file=sys.stderr)
        sys.exit(1)

    if args.repair:
        if args.incremental:
            parser.error("--repair and --incremental cannot be combined: --repair works on an "
                         "existing tree, --incremental brings in new PDFs")
        if args.output:
            parser.error("--repair takes the tree to repair as FOLDER; drop --output")
        if args.rekey_titleblock:
            parser.error("--repair does not re-key drawings; run --rekey-titleblock with a "
                         "normal run")

    output = (_expand_user(args.output) if args.output else folder)
    if not output.is_dir() and not args.dry_run:
        try:
            output.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"ERROR: could not create output folder {output}: {e}",
                  file=sys.stderr)
            sys.exit(1)
    return folder, output


def _log_run_header(log, args, folder, output, run_time, jobs):
    """Startup block: paths, mode, worker count and the operator warnings.

    Order is load-bearing: tests/test_golden_log.py pins the dry-run log
    byte-for-byte.
    """
    log(f"Fermi PDF organizer - {run_time}")
    log(f"Source folder: {folder}")
    if output != folder:
        log(f"Output folder: {output}")
    OCR.reset(enabled=not args.no_ocr)
    _log_ocr_startup(log)
    if args.incremental and not args.output and (folder / "Output").is_dir():
        log(f"WARNING: {folder / 'Output'} exists. Use --output to target it.")
    if not args.incremental and not args.repair and output == folder:
        log("WARNING: in-place run - organized folders inside the input "
            "are re-scanned by later full runs; use --output to keep the "
            "tree separate")
    if os.name == "nt" and str(output).startswith("\\"):
        log("WARNING: output is on a network share (UNC path): the run lock "
            "is not reliable there - coordinate runs manually, never run two "
            "against this output (mapped drive letters to a share are no "
            "safer, they just cannot be detected - see Known limits)")
    log(f"Mode: {run_mode_label(args.dry_run, args.incremental, args.repair)}")
    log(f"  Extraction workers: {jobs} (override with --jobs N)")
    log("")


def _dispatch_mode(args, folder, output, jobs, log):
    """Run the selected mode; returns (ctx, held lock path)."""
    if args.repair:
        return run_repair(folder, dry_run=args.dry_run, log=log,
                          jobs=jobs, hold_lock=True)
    if args.incremental:
        return run_incremental(folder, output, args.dry_run, log, jobs,
                               rekey=args.rekey_titleblock, hold_lock=True)
    return run_full(folder, output, args.dry_run, log, jobs,
                    rekey=args.rekey_titleblock, hold_lock=True)


def _write_artifacts(ctx, args, output, report_path, run_time, log, log_lines,
                     had_tree=True):
    """Post-work: refusal warnings, the OCR block, the .txt report, workbook.

    `had_tree` is whether the output folder existed when the run started. A
    first dry-run into a fresh --output now gets that folder up front (the run
    lock lives inside it and the workbook goes there), but it still writes no
    .txt and no report link: README - a missing --output is created for the
    workbook only.
    """
    skipped = ctx.get("skipped_roots", [])
    if skipped:
        names = ", ".join(r for r, _ in skipped[:5])
        more = f" (+{len(skipped) - 5} more)" if len(skipped) > 5 else ""
        verb = "would be placed" if args.dry_run else "was placed"
        log("  WARNING: placement partially refused - "
            f"{len(skipped)} oversized root(s) skipped ({names}{more}); "
            f"the rest {verb} (bounded orphan/archive copies are still "
            "handled); review the BOM graph (report + workbook still "
            "written)")
    elif ctx.get("placement_refused"):
        log("  WARNING: placement refused - folder placement skipped (bounded "
            "orphan/archive copies still ran); review the "
            "BOM graph (report + workbook still written)")

    # Cache-replayed events are excluded by report_lines, so an all-reused
    # run has nothing to report here.
    ocr_lines = OCR.report_lines() if OCR.enabled and OCR.events else []
    if ocr_lines:
        log("")
        log("--- OCR (scanned pages) ---")
        for line in ocr_lines:
            log(line)

    if had_tree:
        try:
            _write_report(report_path, log_lines)
            log(f"  Report saved to:     {report_path}")
        except OSError as e:
            log(f"  WARNING: report not saved ({report_path}): {e}")
    else:
        log(f"  Report NOT saved (no output folder at run start): {output}")

    # report_path None for a run that wrote no .txt: the workbook uses it only
    # as the history row's report link, which must stay empty.
    _refresh_workbook(ctx, output, report_path if had_tree else None, run_time,
                      args.dry_run, args.incremental, log, repair=args.repair)


def _refusal_exit_code(ctx):
    """2 when the run placed nothing (or repair needs review), else 0."""
    if ctx.get("placement_refused") or ctx.get("repair_required"):
        return 2
    return 0


def _plain_log_text(msg):
    """Escape control and bidi characters before a line is printed and archived.

    Drawing NAMEs are untrusted PDF text. An ESC/OSC sequence retitles or
    clears the operator's terminal, a carriage return overwrites the line it
    reports on, and a bidi override reverses the text that follows it - the
    same bytes persist in the .txt report. They are rendered as visible
    escapes instead. A newline is escaped for the same reason: a filename can
    carry one on POSIX and it would forge a whole extra report line. Tab stays
    as it is - it is the only whitespace the report layout uses.
    """
    return _LOG_CTRL_RE.sub(_escape_char, str(msg))


def _escape_char(match):
    """Render one matched character as a \\xNN or \\uNNNN escape."""
    ch = match.group()
    return "\\u%04x" % ord(ch) if ord(ch) > 0xff else "\\x%02x" % ord(ch)


def _open_exclusive(path):
    """Create `path` for writing without ever writing through what is there.

    O_CREAT|O_EXCL refuses a link planted at the predictable PID-named
    sibling, so its target is never truncated. The mode keeps the artifact a
    plain data file on POSIX (os.open's default 0o777 would add the execute
    bit). A sibling left by a hard-killed run would otherwise turn every
    later run that reuses that PID into a silent "report not saved" warning,
    so an existing name is unlinked (unlink never follows a link) and the
    create retried once; the retry still uses O_EXCL, so a link planted
    between the two calls fails the write rather than being followed.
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


def _write_report(report_path, log_lines):
    """Write the .txt report as UTF-8, escaping undecodable filename bytes.

    `_console_safe` only degrades the console line. On POSIX a filename with
    bytes the locale cannot decode reaches the log as lone surrogates
    (os.fsdecode), which plain UTF-8 refuses to encode - the write raised
    after placement had already copied files. `backslashreplace` renders them
    as visible \\udcXX escapes, so the report is always written and stays valid
    UTF-8. OSError still propagates to the caller's warning.

    The text goes to a PID-named sibling first and is renamed into place:
    `write_text` on the final name follows a pre-planted symlink or hardlink in
    a shared output folder and truncates whatever it points at. The sibling is
    created by `_open_exclusive`, and the write goes through the returned
    handle (not re-opened by name); the short suffix keeps the transient name
    inside the OS path limit. A failure after the create removes the sibling,
    and `os.fdopen` failing closes the descriptor before that cleanup.
    """
    tmp = report_path.with_name(f"{report_path.name}.~{os.getpid()}")
    fd = _open_exclusive(tmp)
    try:
        try:
            f = os.fdopen(fd, "w", encoding="utf-8",
                          errors="backslashreplace")
        except BaseException:
            os.close(fd)
            raise
        with f:
            f.write("\n".join(log_lines) + "\n")
        os.replace(tmp, report_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _console_safe(msg, stream=None):
    """Render `msg` so the console stream can encode it.

    A drawing NAME or an operator path outside the console code page (cp1252
    on a default Windows install) makes print() raise UnicodeEncodeError;
    uncaught, that aborts the run - possibly after placement copies were
    written and before the .txt report exists. Unencodable characters are
    rendered as visible backslash escapes (\\xNN, \\uNNNN or \\UXXXXXXXX,
    whichever `backslashreplace` picks), the same treatment _plain_log_text
    gives control characters. The .txt report keeps the real text: it is
    written as UTF-8, so only the console line is degraded.
    """
    stream = sys.stdout if stream is None else stream
    encoding = getattr(stream, "encoding", None)
    if not encoding or msg.isascii():
        return msg
    try:
        msg.encode(encoding)
    except UnicodeEncodeError:
        return msg.encode(encoding, "backslashreplace").decode(encoding, "replace")
    return msg


def main(argv=None):
    """Parse args, run the selected mode, write the report + live workbook."""
    try:
        _run_main(argv)
    except KeyboardInterrupt:
        # run_* releases the run lock from a BaseException handler, so an
        # interrupt leaves no stale lock. Exit 130 (the shell's convention for
        # SIGINT) instead of a traceback that reads like an unexpected crash.
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)


def _run_main(argv=None):
    """main()'s body, kept separate so KeyboardInterrupt maps to exit 130."""
    parser, args = _parse_args(argv)
    folder, output = _resolve_folders(parser, args)
    # Whether the tree existed when the run started: acquire_run_lock creates
    # a missing --output up front, but a first dry-run still skips the .txt
    # report and its workbook link (see _write_artifacts).
    had_tree = output.is_dir()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = output / f"organize_fermi_pdfs_report_{timestamp}.txt"
    log_lines = []

    def log(msg):
        msg = _plain_log_text(msg)
        print(_console_safe(msg))
        log_lines.append(msg)

    run_time = datetime.now().isoformat(timespec="seconds")
    jobs = resolve_jobs(args.jobs)
    _log_run_header(log, args, folder, output, run_time, jobs)

    try:
        ctx, held = _dispatch_mode(args, folder, output, jobs, log)
    except NoPDFsFoundError:
        sys.exit(1)
    except LockLostError as e:
        # Stolen mid-run: the tree may hold partial writes, hence exit 2
        # (same as placement-refused) rather than the clean-refusal exit 1.
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
    except RunLockedError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        # The lock spans the shared-file post-work too - but re-verify it first:
        # a steal during the run leaves the report/workbook writes to the other
        # run. Discard post-work (never clobber) and exit 2 like a mid-run loss.
        # Checking inside this try keeps the release below in charge of the
        # whole post-dispatch span it starts. An interrupt landing between the
        # dispatch return and this try still exits 130 with the lock in place;
        # the 2 h stale steal clears that leftover.
        if run_lock_lost(held):
            log("  ERROR: run lock lost during the run (stolen while paused?) - "
                "discarding report/workbook writes to avoid clobbering the other run")
            abandon_run_lock(held)
            held = None  # the file is the stealer's; release must not unlink it
            sys.exit(2)

        _write_artifacts(ctx, args, output, report_path, run_time, log, log_lines,
                         had_tree)
    finally:
        # The lock spans the shared-file post-work too: report + workbook are
        # read-modify-write files, so a second run must not enter until they
        # are done. run_* acquired it; only the CLI holder releases it here.
        release_run_lock(held)

    # Refusal is a non-success outcome: distinct exit code so scripts notice
    # without reading the log. Report + workbook are already written above.
    code = _refusal_exit_code(ctx)
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
