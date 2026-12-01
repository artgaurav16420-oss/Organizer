"""In-process cli.main tests: exit codes + dry-run artifacts."""
import os
import sys
from pathlib import Path

import pytest

from fermi_organizer import cli as cli_module
from fermi_organizer import extraction


def test_cli_main_missing_folder_exits_1(monkeypatch, tmp_path):
    missing = tmp_path / "nope"
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(missing)])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 1


def test_cli_main_dry_run_writes_report_and_xlsx(monkeypatch, tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD PART",
        "NAME",
        "Parent",
    ])
    make_pdf(in_dir / "F10126107.pdf", [
        "NAME",
        "Child part",
        "USED ON",
        "F10126106",
    ])
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--dry-run",
                         "--no-ocr", "--jobs", "1"])
    assert cli_module.main() is None

    reports = list(out.glob("organize_fermi_pdfs_report_*.txt"))
    assert len(reports) == 1
    assert "Mode: DRY-RUN" in reports[0].read_text(encoding="utf-8")
    assert (out / "organize_fermi_report.xlsx").is_file()
    assert not list(out.rglob("*.pdf"))


def test_first_dry_run_locks_the_workbook_write(monkeypatch, tmp_path, make_pdf):
    # A dry-run into a fresh --output used to run unlocked, then create the
    # folder in the post-work and read-modify-write the shared workbook +
    # history sidecar. A concurrent run must now be refused while those
    # writes happen, i.e. the lock spans the post-work.
    import json

    import fermi_report_xlsx as fx

    from fermi_organizer.fsops import (
        RUN_LOCK_NAME,
        RunLockedError,
        acquire_run_lock,
        release_run_lock,
    )

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "Part"])
    out = tmp_path / "fresh"
    seen = []
    real_refresh = fx.refresh_from_run

    def refresh_under_lock(*a, **k):
        try:
            lock = acquire_run_lock(out, True, lambda m: None)
        except RunLockedError:
            seen.append("locked")
        else:
            seen.append("unlocked")
            release_run_lock(lock)
        return real_refresh(*a, **k)

    monkeypatch.setattr(fx, "refresh_from_run", refresh_under_lock)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--dry-run", "--no-ocr",
                         "--jobs", "1"])
    assert cli_module.main() is None

    assert seen == ["locked"]
    assert out.is_dir()
    assert len(list(out.glob("organize_fermi_report.xlsx"))) == 1
    sidecar = out / "organize_fermi_report.xlsx.history.json"
    rows = json.loads(sidecar.read_text(encoding="utf-8"))["runs"]
    assert len(rows) == 1
    assert rows[0][7] == ""  # no .txt to link for a first dry-run
    assert not list(out.glob("organize_fermi_pdfs_report_*.txt"))
    assert not (out / RUN_LOCK_NAME).exists()


def test_cli_main_repair_writes_report_and_exits_clean(monkeypatch, tmp_path, make_pdf):
    from fermi_organizer.runmodes import run_full
    src = tmp_path / "src"
    src.mkdir()
    make_pdf(src / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    make_pdf(src / "F10126107.pdf", ["NAME", "Child part"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(out), "--repair",
                         "--no-ocr", "--jobs", "1"])
    assert cli_module.main() is None

    report = max(out.glob("organize_fermi_pdfs_report_*.txt"))
    text = report.read_text(encoding="utf-8")
    assert "Mode: REPAIR" in text
    assert "--- Repair (tree reconciliation) ---" in text
    assert "Needs manual review:    0" in text


@pytest.mark.parametrize("extra", [
    ["--incremental"],
    ["--output", "somewhere"],
    ["--rekey-titleblock"],
])
def test_cli_main_repair_rejects_conflicting_flags(monkeypatch, tmp_path, extra):
    tree = tmp_path / "tree"
    tree.mkdir()
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(tree), "--repair"] + extra)
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 2


def _minimal_ctx():
    return {
        "counters": {"scanned": 0, "roots": 0, "copies": 0, "cycles": 0,
                     "warnings": 0},
        "missing": [],
        "chk": [],
        "orphans": [],
        "roots": [],
        "used_on_mismatches": [],
        "used_on_bugs": [],
        "titleblock_mismatches": [],
        "scanned": [],
        "watermarks": [],
        "names": {},
    }


def test_refresh_workbook_uses_explicit_run_time(tmp_path, monkeypatch):
    import fermi_report_xlsx as fx

    captured = {}
    monkeypatch.setattr(fx, "refresh_from_run",
                        lambda **kw: captured.update(kw))
    logged = []

    cli_module._refresh_workbook(_minimal_ctx(), tmp_path, None,
                                 "2026-10-08T01:02:03", True, False,
                                 logged.append)

    assert captured["run_time"] == "2026-10-08T01:02:03"
    assert captured["placement_refused"] is False


def test_refresh_workbook_passes_skipped_roots(tmp_path):
    from openpyxl import load_workbook

    ctx = _minimal_ctx()
    ctx.update({
        "placement_refused": True,
        "skipped_roots": [("F10126106", 2), ("F10126109", 3)],
    })
    logged = []
    cli_module._refresh_workbook(ctx, tmp_path, None,
                                 "2026-10-08T01:02:03", True, False,
                                 logged.append)

    xlsx = tmp_path / "organize_fermi_report.xlsx"
    assert xlsx.is_file()
    wb = load_workbook(xlsx)
    dash = wb["Dashboard"]

    row_count = None
    for row in dash.iter_rows(values_only=True):
        if len(row) > 1 and row[1] == "Placement refused":
            row_count = row[5]
            break

    assert row_count == 2


def test_refresh_workbook_walks_the_output_tree_once(tmp_path, monkeypatch,
                                                    make_pdf):
    # The NAME fallback and the Files/Dashboard scan read the same unchanged
    # tree. One enumeration must serve both; two back-to-back walks were a
    # full O(tree) pass per run.
    pytest.importorskip("openpyxl")
    out = tmp_path / "out"
    for stem, name in (("F10126106", "Parent"), ("F10126107", "Child")):
        folder = out / f"{stem} {name}"
        folder.mkdir(parents=True)
        make_pdf(folder / f"{stem}.pdf", ["NAME", name])

    real_walk = os.walk
    walked = []

    def recording_walk(top, *a, **k):
        walked.append(os.fspath(top))
        return real_walk(top, *a, **k)

    monkeypatch.setattr(os, "walk", recording_walk)
    logged = []
    cli_module._refresh_workbook(_minimal_ctx(), out, None,
                                 "2026-12-01T10:00:00", False, True,
                                 logged.append)

    assert [w for w in walked if w == str(out)] == [str(out)]

    # The single walk is not bought by skipping the workbook: its Files sheet
    # still lists both stems.
    from openpyxl import load_workbook
    xlsx = out / "organize_fermi_report.xlsx"
    assert xlsx.is_file()
    files = load_workbook(xlsx)["Files"]
    stems = [v for v in (files.cell(row=r, column=1).value
                         for r in range(2, files.max_row + 1)) if v]
    assert stems == ["F10126106", "F10126107"]


def test_refresh_workbook_logs_exception_type_and_traceback(tmp_path,
                                                            monkeypatch):
    import fermi_report_xlsx as fx

    def boom(**kw):
        raise ValueError("boom")

    monkeypatch.setattr(fx, "refresh_from_run", boom)
    logged = []

    cli_module._refresh_workbook(_minimal_ctx(), tmp_path, None,
                                 "2026-10-08T01:02:03", True, False,
                                 logged.append)

    text = "\n".join(logged)
    assert "ValueError: boom" in text
    assert "Traceback (most recent call last)" in text


def test_cli_main_placement_refused_exits_2(monkeypatch, tmp_path, make_pdf):
    # Over-cap placement still exits 2, but only the oversized root is
    # skipped: the rest is placed and the report names the skipped root.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    make_pdf(in_dir / "F10126107.pdf", [
        "NAME", "Child part", "USED ON", "F10126106"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 SECOND CHILD", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr", "--jobs", "1"])

    with pytest.raises(SystemExit) as exc:
        cli_module.main()

    assert exc.value.code == 2
    # Report + workbook are still written before the nonzero exit.
    reports = list(out.glob("organize_fermi_pdfs_report_*.txt"))
    assert reports
    assert (out / "organize_fermi_report.xlsx").is_file()
    # The kept root placed, the skipped one absent, the report says which.
    assert (out / "F10126109 Parent two" / "F10126109.pdf").is_file()
    assert not list(out.rglob("F10126106*.pdf"))
    text = reports[0].read_text(encoding="utf-8")
    assert "partially refused - 1 oversized root(s) skipped (F10126106)" in text


def test_cli_main_partial_refusal_dry_run_says_would_be_placed(
        monkeypatch, tmp_path, make_pdf):
    # Dry-run copies nothing: the partial-refusal warning must not claim the
    # rest "was placed".
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 SECOND CHILD", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr", "--jobs", "1",
                         "--dry-run"])

    with pytest.raises(SystemExit) as exc:
        cli_module.main()

    assert exc.value.code == 2
    reports = list(out.glob("organize_fermi_pdfs_report_*.txt"))
    assert reports
    text = reports[0].read_text(encoding="utf-8")
    assert "the rest would be placed" in text
    assert "was placed" not in text
    assert not any(out.rglob("*.pdf"))


def test_cli_main_refused_without_skips_logs_generic_warning(
        monkeypatch, tmp_path, capsys):
    # Defensive branch: refused with an empty skip list (a pre-check drop the
    # backstop later absorbs) keeps the old generic message and exit code.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    ctx = _minimal_ctx()
    ctx.update({"placement_refused": True, "skipped_roots": []})
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: False)
    monkeypatch.setattr(cli_module, "release_run_lock", lambda held: None)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr"])

    with pytest.raises(SystemExit) as exc:
        cli_module.main()

    assert exc.value.code == 2
    assert ("placement refused - folder placement skipped"
            in capsys.readouterr().out)


def test_cli_main_empty_folder_exits_1(monkeypatch, tmp_path):
    # A directory with no PDFs at all: NoPDFsFoundError -> exit 1 at main()
    # (the runmodes-level raise was tested; the CLI glue was not).
    empty = tmp_path / "in"
    empty.mkdir()
    (empty / "notes.txt").write_text("not a pdf")
    monkeypatch.setattr(sys, "argv", ["organize_fermi_pdfs.py", str(empty)])

    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 1


def test_log_ocr_startup_disabled_line(monkeypatch):
    logged = []
    monkeypatch.setattr(extraction.OCR, "enabled", False)
    cli_module._log_ocr_startup(logged.append)
    assert logged == ["OCR: disabled"]


def test_log_ocr_startup_unavailable_line(monkeypatch):
    logged = []
    monkeypatch.setattr(extraction.OCR, "enabled", True)
    monkeypatch.setattr(extraction.OCR, "ensure_tesseract", lambda: None)
    monkeypatch.setattr(extraction.OCR, "reason", "tesseract not found")
    cli_module._log_ocr_startup(logged.append)
    assert logged == ["OCR: unavailable (tesseract not found; text layers are "
                      "still parsed, even on a page short enough to be routed "
                      "to OCR, but content that exists only as an image cannot "
                      "be read - such a sheet's NAME and parts list are missed, "
                      "and it is placed only when a readable parent's parts "
                      "list names it)"]


def test_log_ocr_startup_enabled_with_version_and_old_warning(monkeypatch):
    logged = []
    monkeypatch.setattr(extraction.OCR, "enabled", True)
    monkeypatch.setattr(extraction.OCR, "ensure_tesseract", lambda: "/x/tesseract")
    monkeypatch.setattr(extraction.OCR, "tesseract_path", "/x/tesseract")
    floor = cli_module._OCR_SECURITY_FLOOR
    floor_txt = ".".join(str(part) for part in floor)
    # Borrow from the field above when a component is 0: `5.5.0` minus one
    # patch is `5.5.-1`, which the digit parse reads as 5.5.1 - above the
    # floor, so no warning fires and the test would fail for the wrong reason.
    if floor[2]:
        below = f"{floor[0]}.{floor[1]}.{floor[2] - 1}"
    elif floor[1]:
        below = f"{floor[0]}.{floor[1] - 1}.99"
    else:
        below = f"{floor[0] - 1}.99.99"
    monkeypatch.setattr(extraction.OCR, "version", below)
    cli_module._log_ocr_startup(logged.append)
    assert logged[0] == f"OCR: enabled (tesseract: /x/tesseract, v{below})"
    # Below the floor: warn, never refuse (the CLI OCR calls are
    # subprocess-bounded). The message names the floor itself, so a CVE list
    # embedded in it cannot go stale, and a constant bump without the message
    # fails here.
    assert f"older than v{floor_txt}" in logged[1]

    logged.clear()
    monkeypatch.setattr(extraction.OCR, "version", floor_txt)
    cli_module._log_ocr_startup(logged.append)
    assert logged == [f"OCR: enabled (tesseract: /x/tesseract, v{floor_txt})"]

    logged.clear()
    monkeypatch.setattr(extraction.OCR, "version", "4.1.0")
    cli_module._log_ocr_startup(logged.append)
    assert logged[0] == "OCR: enabled (tesseract: /x/tesseract, v4.1.0)"
    assert "older than v5" in logged[1]


def test_log_ocr_startup_unparseable_version_stays_quiet(monkeypatch):
    # ensure_tesseract leaves version None when --version has no X.Y.Z token;
    # that must not read as older than the floor.
    logged = []
    monkeypatch.setattr(extraction.OCR, "enabled", True)
    monkeypatch.setattr(extraction.OCR, "ensure_tesseract", lambda: "/x/tesseract")
    monkeypatch.setattr(extraction.OCR, "tesseract_path", "/x/tesseract")
    monkeypatch.setattr(extraction.OCR, "version", None)
    cli_module._log_ocr_startup(logged.append)
    assert logged == ["OCR: enabled (tesseract: /x/tesseract)"]


def test_cli_main_locked_output_exits_1(monkeypatch, tmp_path, make_pdf):
    # A live run lock on the output refuses the run at main() with exit 1.
    from fermi_organizer.fsops import RUN_LOCK_NAME

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "Part"])
    out = tmp_path / "out"
    out.mkdir()
    (out / RUN_LOCK_NAME).write_text('{"pid": 1}', encoding="utf-8")
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr", "--jobs", "1"])

    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 1


def test_run_mode_label_incremental_branch():
    assert cli_module.run_mode_label(True, incremental=True) == "INCREMENTAL (DRY-RUN)"
    assert cli_module.run_mode_label(False, incremental=True) == "INCREMENTAL"


def test_refresh_workbook_import_error(tmp_path):
    sys.modules["fermi_report_xlsx"] = None
    try:
        logged = []
        cli_module._refresh_workbook(_minimal_ctx(), tmp_path, None,
                                     "2026-10-08T01:02:03", True, False,
                                     logged.append)
        assert any("Excel report skipped" in m for m in logged)
    finally:
        sys.modules.pop("fermi_report_xlsx", None)


def test_cli_main_output_mkdir_oserror(monkeypatch, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    out = blocker / "sub"
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr"])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 1


def test_cli_main_incremental_output_exists_warning(monkeypatch, tmp_path,
                                                    capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "Output").mkdir()
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_incremental", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: False)
    monkeypatch.setattr(cli_module, "release_run_lock", lambda held: None)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--incremental", "--no-ocr"])
    assert cli_module.main() is None
    out = capsys.readouterr().out
    assert f"WARNING: {in_dir / 'Output'} exists" in out
    assert "--output" in out


@pytest.mark.skipif(os.name != "nt", reason="UNC guard is Windows-only")
def test_cli_main_unc_path_warning(monkeypatch, tmp_path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: False)
    monkeypatch.setattr(cli_module, "release_run_lock", lambda held: None)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", "\\\\server\\share", "--dry-run", "--no-ocr"])
    assert cli_module.main() is None
    assert "WARNING: output is on a network share (UNC path)" in capsys.readouterr().out


def test_cli_main_lock_lost_error(monkeypatch, tmp_path):
    from fermi_organizer.fsops import LockLostError

    in_dir = tmp_path / "in"
    in_dir.mkdir()

    def boom(*a, **k):
        raise LockLostError("lost")

    monkeypatch.setattr(cli_module, "run_full", boom)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir), "--no-ocr"])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 2


def test_cli_main_run_lock_lost(monkeypatch, tmp_path):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: True)
    monkeypatch.setattr(cli_module, "abandon_run_lock", lambda held: None)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir), "--no-ocr"])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 2


def test_cli_main_lock_lost_keeps_the_stealers_lock(monkeypatch, tmp_path):
    # After abandon_run_lock the CLI must pass None to release_run_lock in the
    # finally block: with the heartbeat entry gone, release takes its
    # token-less branch and unlinks unconditionally, deleting the new
    # holder's live lock.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    lock = out / ".fermi_organizer.lock"
    lock.write_text("stealer", encoding="utf-8")
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, lock))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: True)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr"])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 2
    assert lock.read_text(encoding="utf-8") == "stealer", (
        "the stolen lock belongs to the new holder and must survive")


def test_unresolvable_tilde_exits_1_without_a_traceback(monkeypatch, capsys):
    # Path.expanduser raises RuntimeError on POSIX when the home of a
    # `~user` spelling cannot be resolved; that is a bad path like any other.
    def boom(self):
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "expanduser", boom)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", "~nosuchuser"])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 1
    assert "ERROR: cannot resolve" in capsys.readouterr().err


def test_cli_main_ocr_events_reported(monkeypatch, tmp_path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: False)
    monkeypatch.setattr(cli_module, "release_run_lock", lambda held: None)
    monkeypatch.setattr(cli_module.OCR, "reset", lambda enabled=True: None)
    monkeypatch.setattr(cli_module.OCR, "enabled", True)
    monkeypatch.setattr(cli_module.OCR, "events", {"a": {}})
    monkeypatch.setattr(cli_module.OCR, "report_lines", lambda: ["line1"])
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr"])
    assert cli_module.main() is None
    out_text = capsys.readouterr().out
    assert "--- OCR (scanned pages) ---" in out_text
    assert "line1" in out_text


def test_cli_main_report_write_oserror(monkeypatch, tmp_path, capsys):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    ctx = _minimal_ctx()
    monkeypatch.setattr(cli_module, "run_full", lambda *a, **k: (ctx, None))
    monkeypatch.setattr(cli_module, "run_lock_lost", lambda held: False)
    monkeypatch.setattr(cli_module, "release_run_lock", lambda held: None)

    original_open = os.open

    def boom(path, flags, *a, **k):
        # _write_report opens its sibling with os.open rather than write_text,
        # so the injected failure has to hit that call.
        if "organize_fermi_pdfs_report_" in str(path):
            raise OSError("no write")
        return original_open(path, flags, *a, **k)

    monkeypatch.setattr(cli_module.os, "open", boom)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr"])
    assert cli_module.main() is None
    out_text = capsys.readouterr().out
    assert "WARNING: report not saved" in out_text


def test_cli_main_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path / "nope")])
    src_path = Path(cli_module.__file__)
    ns = dict(cli_module.__dict__)
    ns["__name__"] = "__main__"
    ns["__package__"] = "fermi_organizer"
    with pytest.raises(SystemExit):
        exec(compile(src_path.read_text(encoding="utf-8"), str(src_path), "exec"), ns)


def test_plain_log_text_escapes_control_characters():
    # A drawing NAME is untrusted PDF text: ESC/OSC sequences retitle or clear
    # the operator's terminal, and the same bytes land in the .txt report.
    assert cli_module._plain_log_text("PWN\x1b[2Jowned\x07 x") == "PWN\\x1b[2Jowned\\x07 x"
    assert cli_module._plain_log_text("plain line") == "plain line"
    # Tab is the only whitespace the report layout uses.
    assert cli_module._plain_log_text("a\tb") == "a\tb"


def test_plain_log_text_escapes_carriage_return_and_bidi_overrides():
    # A bare CR returns the cursor to column 0 and lets the next NAME overwrite
    # the line just reported; a bidi override reverses everything after it.
    # Both are rendered, and a non-Latin-1 character keeps its four-digit form.
    assert cli_module._plain_log_text("ok\rforged") == "ok\\x0dforged"
    assert cli_module._plain_log_text("part‮gnp.exe") == "part\\u202egnp.exe"
    assert cli_module._plain_log_text("a⁦b⁩c") == "a\\u2066b\\u2069c"
    # The marks that reorder without an explicit override count too: RLM and
    # ALM change what the operator reads next to a part number.
    assert cli_module._plain_log_text("a‏b؜c") == "a\\u200fb\\u061cc"


def test_plain_log_text_escapes_newline_so_a_name_cannot_forge_a_line():
    # A POSIX filename may contain LF; printed raw it starts an extra report
    # line that reads like a finding of its own.
    assert cli_module._plain_log_text("a\nb") == "a\\x0ab"
    assert cli_module._plain_log_text("") == ""
    # LS/PS are line breaks to a Unicode-aware reader (and to many log
    # viewers), so they forge lines the same way LF does.
    assert cli_module._plain_log_text("a b c") == "a\\u2028b\\u2029c"


def test_control_char_name_is_escaped_in_report_and_workbook(
        monkeypatch, tmp_path, make_pdf, capsys):
    # end to end: the NAME reaches the console, the .txt and the workbook.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "Bracket assembly"])
    evil = "PWN\x1b[2J\x1b]0;owned\x07 ASSY"
    monkeypatch.setattr(extraction, "extract_drawing_name", lambda doc: evil)
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(in_dir),
                         "--output", str(out), "--no-ocr", "--jobs", "1"])
    assert cli_module.main() is None

    report = next(out.glob("organize_fermi_pdfs_report_*.txt"))
    text = report.read_text(encoding="utf-8")
    assert "\x1b" not in text and "\x07" not in text
    assert "\\x1b[2J" in text
    assert "\x1b" not in capsys.readouterr().out
    # The workbook still gets built (a raw C0 byte would abort openpyxl).
    assert (out / "organize_fermi_report.xlsx").is_file()


def test_write_report_survives_an_undecodable_filename_byte(tmp_path):
    # POSIX hands back a filename whose bytes the locale cannot decode as lone
    # surrogates (os.fsdecode). UTF-8 refuses to encode them, so the plain
    # write raised after placement had already copied files and the run exited
    # without a report. backslashreplace makes the report always writable.
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    cli_module._write_report(report, ["ok line", "bad \udcff name"])

    # Valid UTF-8: the surrogate is rendered as a visible escape, not dropped.
    assert report.read_bytes().decode("utf-8").splitlines() == [
        "ok line", "bad \\udcff name"]


def test_write_report_does_not_follow_a_preplanted_link(tmp_path):
    # A shared output folder can hold a link planted at the report's name.
    # write_text() on the final name truncates and rewrites the link target,
    # so the link's contents must be untouched after the run.
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    try:
        os.link(victim, report)
    except OSError:
        pytest.skip("hardlinks unavailable on this filesystem")

    cli_module._write_report(report, ["ok line"])

    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert report.read_text(encoding="utf-8") == "ok line\n"
    assert report.stat().st_nlink == 1


def test_write_report_replaces_a_preplanted_tmp_link(tmp_path):
    # A link planted at the temporary name is unlinked (the link itself,
    # never its target, since unlink does not follow) and the report is then
    # created fresh there, so the write neither follows nor fails on it.
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    tmp = report.with_name(f"{report.name}.~{os.getpid()}")
    try:
        os.link(victim, tmp)
    except OSError:
        pytest.skip("hardlinks unavailable on this filesystem")

    cli_module._write_report(report, ["ok line"])

    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert report.read_text(encoding="utf-8") == "ok line\n"
    assert report.stat().st_nlink == 1


def test_write_report_replaces_a_stale_sibling(tmp_path):
    # A hard-killed run leaves the PID-named sibling behind. A later run that
    # reuses the PID must still write its report, not degrade to a silent
    # "report not saved" warning.
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    tmp = report.with_name(f"{report.name}.~{os.getpid()}")
    tmp.write_text("partial\n", encoding="utf-8")

    cli_module._write_report(report, ["ok line"])

    assert report.read_text(encoding="utf-8") == "ok line\n"
    assert not tmp.exists()


def test_write_report_is_not_executable(tmp_path):
    # os.open defaults to 0o777; a data file opened through it must still land
    # 0o666 & ~umask like write_text did, not gain the execute bit.
    if os.name == "nt":
        pytest.skip("POSIX permission bits")
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    cli_module._write_report(report, ["ok line"])
    assert report.stat().st_mode & 0o111 == 0


def test_write_report_closes_the_fd_when_fdopen_fails(tmp_path, monkeypatch):
    # fdopen failing must close the descriptor and remove the created
    # sibling, not leak both.
    report = tmp_path / "organize_fermi_pdfs_report.txt"
    captured = []

    def boom(fd, *a, **k):
        captured.append(fd)
        raise OSError("fdopen failed")

    monkeypatch.setattr(cli_module.os, "fdopen", boom)
    with pytest.raises(OSError):
        cli_module._write_report(report, ["ok line"])
    assert not [p for p in tmp_path.iterdir() if ".~" in p.name]
    with pytest.raises(OSError):
        os.fstat(captured[0])  # closed: an open fd would still stat


def test_usage_text_names_the_launcher_not_the_module():
    # python -m fermi_organizer.cli used to print "usage: cli.py ..." so the
    # help never named the documented launcher.
    assert cli_module.build_parser().prog == "organize_fermi_pdfs.py"


def test_input_folder_expands_a_leading_tilde(monkeypatch, tmp_path, make_pdf):
    # PowerShell does not expand "~/..." inside a quoted argument; passing the
    # literal path used to exit 1 with "not a directory".
    make_pdf(tmp_path / "F10126106.pdf", ["NAME", "Bracket assembly"])
    real = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path) if p == "~" else real(p))
    out = tmp_path / "Output"
    out.mkdir()
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", "~", "--output", str(out),
                         "--dry-run", "--no-ocr", "--jobs", "1"])
    assert cli_module.main() is None
    assert list(out.glob("organize_fermi_pdfs_report_*.txt"))


def test_keyboard_interrupt_exits_130(monkeypatch, tmp_path, capsys):
    # A Ctrl-C surfaced as a traceback and the interpreter's exit 1, which
    # scripts read as a refused run rather than an interrupt.
    monkeypatch.setattr(cli_module, "_dispatch_mode",
                        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(sys, "argv",
                        ["organize_fermi_pdfs.py", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cli_module.main()
    assert exc.value.code == 130
    assert "Interrupted." in capsys.readouterr().err
