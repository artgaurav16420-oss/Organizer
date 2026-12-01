"""End-to-end run_full / run_incremental on generated PDFs (tmp dirs only)."""
import json
import re
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pymupdf
import pytest

from fermi_organizer import extraction, fsops, runmodes
from fermi_organizer.fsops import (
    LockLostError,
    RunLockedError,
    abandon_run_lock,
    acquire_run_lock,
    release_run_lock,
)
from fermi_organizer.runmodes import (
    NoPDFsFoundError,
    _ensure_lock,
    _log_summary,
    _log_unplaced,
    _swap_revision_files,
    _titleblock_mismatches,
    run_full,
    run_incremental,
)


def test_run_full_hold_lock_spans_caller_post_work(tmp_path, make_pdf):
    # FIX-203: with hold_lock the run returns (ctx, lock) and keeps the tree
    # locked past return, so the caller's report/workbook writes cannot
    # interleave with a second run; default behavior is unchanged.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "Part"])
    out = tmp_path / "out"
    out.mkdir()

    ctx, lock = run_full(in_dir, out, True, lambda m: None, jobs=1,
                         hold_lock=True)

    assert isinstance(ctx, dict) and lock is not None and lock.is_file()
    with pytest.raises(RunLockedError):
        run_full(in_dir, out, True, lambda m: None, jobs=1)
    release_run_lock(lock)
    ctx2 = run_full(in_dir, out, True, lambda m: None, jobs=1)
    assert isinstance(ctx2, dict)


def test_ensure_lock_passes_when_held_or_unlocked(tmp_path):
    # No loss flagged: silent pass, including the unlocked (None) run.
    out = tmp_path / "out"
    out.mkdir()
    logged = []
    lock = acquire_run_lock(out, False, logged.append)
    try:
        assert _ensure_lock(lock, logged.append) is None
        assert _ensure_lock(None, logged.append) is None
        assert logged == []
    finally:
        release_run_lock(lock)


def test_ensure_lock_aborts_lost_run(tmp_path):
    # Flagged loss: LockLostError (a RunLockedError) with an ERROR line.
    out = tmp_path / "out"
    out.mkdir()
    logged = []
    lock = acquire_run_lock(out, False, logged.append)
    try:
        fsops._heartbeats[str(lock)][2].set()  # heartbeat observed a steal
        with pytest.raises(LockLostError):
            _ensure_lock(lock, logged.append)
        assert any("ERROR" in m and "lock lost" in m for m in logged)
    finally:
        abandon_run_lock(lock)


def test_run_wrappers_abandon_stealer_lock_on_loss(tmp_path, monkeypatch):
    # A mid-run LockLostError must stop the heartbeat WITHOUT unlinking:
    # the lock file belongs to the stealer now.
    import fermi_organizer.runmodes as runmodes

    out = tmp_path / "out"
    out.mkdir()

    def fake_inner(*a, **k):
        lock = k.get("lock")
        fsops._heartbeats[str(lock)][2].set()
        from fermi_organizer.runmodes import _ensure_lock as ensure
        ensure(lock, lambda m: None)

    for runner, inner_name in ((run_full, "_run_full_inner"),
                               (run_incremental, "_run_incremental_inner")):
        monkeypatch.setattr(runmodes, inner_name, fake_inner)
        with pytest.raises(LockLostError):
            runner(tmp_path, out, True, lambda m: None, jobs=1)
        assert (out / ".fermi_organizer.lock").is_file()
        assert str(out / ".fermi_organizer.lock") not in fsops._heartbeats
        # Reset for the next iteration (content is still ours here).
        release_run_lock(out / ".fermi_organizer.lock")


def test_swap_revision_files_aborts_on_lost_lock(tmp_path):
    # Pre-swap check: a stolen lock raises before os.replace, so the tree is
    # untouched (old revision in place, nothing archived, no staging left).
    from fermi_organizer.runmodes import _swap_revision_files

    out = tmp_path / "out"
    tree = out / "F10126106 Assembly"
    tree.mkdir(parents=True)
    old = tree / "F10126106.pdf"
    old.write_bytes(b"old-rev")
    new = tmp_path / "F10126106_B.pdf"
    new.write_bytes(b"new-rev")
    sup = out / "_superseded"
    sup.mkdir()

    logged = []
    lock = acquire_run_lock(out, False, logged.append)
    try:
        fsops._heartbeats[str(lock)][2].set()  # stolen before the swap
        with pytest.raises(LockLostError):
            _swap_revision_files([old], new, sup, out, False, logged.append,
                                 lock=lock)
        assert any("lock lost" in m for m in logged)
    finally:
        abandon_run_lock(lock)
    assert old.read_bytes() == b"old-rev"
    assert list(sup.glob("*.pdf")) == []
    assert list(tree.glob("*.supersede_tmp.*")) == []


def test_swap_revision_files_sees_file_steal(tmp_path):
    # Synchronous detection on the swap path: replaced lock content (no tick,
    # no flag) aborts before os.replace with the tree untouched.
    from fermi_organizer.runmodes import _swap_revision_files

    out = tmp_path / "out"
    tree = out / "F10126106 Assembly"
    tree.mkdir(parents=True)
    old = tree / "F10126106.pdf"
    old.write_bytes(b"old-rev")
    new = tmp_path / "F10126106_B.pdf"
    new.write_bytes(b"new-rev")
    sup = out / "_superseded"
    sup.mkdir()

    logged = []
    lock = acquire_run_lock(out, False, logged.append)
    try:
        lock.write_bytes(b'{"pid": 999999, "host": "stealer"}')
        with pytest.raises(LockLostError):
            _swap_revision_files([old], new, sup, out, False, logged.append,
                                 lock=lock)
        assert any("lock lost" in m for m in logged)
    finally:
        abandon_run_lock(lock)
    assert old.read_bytes() == b"old-rev"
    assert list(sup.glob("*.pdf")) == []
    assert list(tree.glob("*.supersede_tmp.*")) == []


def _write_parent(make_pdf, folder, name="Test Parent"):
    return make_pdf(folder / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD PART",
        "NAME",
        name,
    ])


def _write_child(make_pdf, folder, name="Child part"):
    return make_pdf(folder / "F10126107.pdf", [
        "NAME",
        name,
        "USED ON",
        "F10126106",
    ])


def _write_standalone(make_pdf, folder, name="Standalone part"):
    return make_pdf(folder / "F10126108.pdf", ["NAME", name])


def _count_org_task(monkeypatch):
    """Wrap runmodes.org_task with a counting pass-through (real extraction)."""
    calls = []
    real = runmodes.org_task

    def counted(path):
        calls.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(runmodes, "org_task", counted)
    return calls


def test_run_full_empty_folder_raises(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    logged = []
    with pytest.raises(NoPDFsFoundError):
        run_full(empty, tmp_path / "out", True, logged.append, jobs=1)
    assert "No PDFs found in folder." in logged


def test_run_incremental_empty_folder_raises(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    logged = []
    with pytest.raises(NoPDFsFoundError):
        run_incremental(empty, tmp_path / "out", True, logged.append, jobs=1)
    assert "No PDFs found in folder." in logged


def test_run_full_dry_run_plans_without_copying(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)

    logged = []
    run_full(in_dir, out, True, logged.append, jobs=1)
    text = "\n".join(logged)

    assert "Found 3 active PDF(s)" in text
    assert "F10126106 Test Parent" in text
    assert "F10126107 Child part" in text
    assert "_orphans" in text
    assert "Would store 1 orphan(s) in _orphans/" in text
    assert "  F10126106 [Test Parent]" in text
    # A dry run wrote nothing, so the summary says what it planned. Match the
    # full line: "PDF copies planned: 3" as a prefix also matches "30".
    assert "  PDF copies planned:  3" in text
    assert not out.exists() or not list(out.rglob("*.pdf"))


def test_run_full_execute_builds_tree_and_orphans(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)

    logged = []
    run_full(in_dir, out, False, logged.append, jobs=1)

    root_folder = out / "F10126106 Test Parent"
    assert (root_folder / "F10126106.pdf").is_file()
    assert (root_folder / "F10126107 Child part" / "F10126107.pdf").is_file()
    assert (out / "_orphans" / "F10126108.pdf").is_file()

    text = "\n".join(logged)
    assert re.search(r"PDFs scanned:\s+3", text)
    assert re.search(r"^  Root assemblies:\s+1", text, re.M)
    assert re.search(r"BOM edges kept:\s+1", text)
    assert re.search(r"Cycles broken:\s+0", text)
    assert re.search(r"PDF copies written:\s+3", text)
    assert "Stored 1 orphan(s) in _orphans/" in text


def test_run_full_unparked_orphan_is_reported_as_unplaced(tmp_path, make_pdf,
                                                          monkeypatch):
    # copy_orphans warns and continues when a park fails, so the orphan then
    # exists nowhere in the tree; it used to disappear from the Unplaced report
    # as well, because every classified orphan was subtracted unconditionally.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)

    real_copy = fsops._copy_atomic

    def refuse_park(src, dst, root):
        if Path(dst).parent.name == "_orphans":
            raise OSError("disk full")
        return real_copy(src, dst, root)

    monkeypatch.setattr(fsops, "_copy_atomic", refuse_park)
    logged = []
    run_full(in_dir, out, False, logged.append, jobs=1)

    assert not (out / "_orphans" / "F10126108.pdf").exists()
    text = "\n".join(logged)
    assert "--- Unplaced PDFs (1) ---" in text
    assert "  F10126108" in text


def test_run_full_adopts_parent_bom_name_for_scanned_child(tmp_path, make_pdf):
    # A scanned child's NAME is OCR output, so a misread still reads as a
    # plausible part name. The parent's parts list carries the same name as a
    # text layer and must win (F10187622 listing F10128174).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD",
        "NAME",
        "Test Parent",
    ])
    # The child carries the misread name and the mock marks its stem as
    # OCR-named, so this exercises replacement rather than a blank-name fill.
    make_pdf(in_dir / "F10126107.pdf",
             ["NAME", "NUT PLATE, MINI -CONFLAIL, xX OQ."])

    logged = []
    with patch.object(runmodes, "_ocr_named_stems", return_value={"F10126107"}):
        ctx = run_full(in_dir, out, False, logged.append, jobs=1)

    assert ctx["names"]["F10126107"] == "NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD"
    assert (out / "F10126106 Test Parent"
            / "F10126107 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD"
            / "F10126107.pdf").is_file()


def test_run_full_fills_missing_name_from_parent_bom(tmp_path, make_pdf):
    # A scanned child whose OCR read no NAME at all (and a text-layer child
    # with an empty NAME cell) are named from the parent's parts list instead
    # of being left as a bare drawing number.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 SPRING, COMPRESSION",
        "F10126108 PLATE, SIDE",
        "NAME",
        "Test Parent",
    ])
    make_pdf(in_dir / "F10126107.pdf", [])          # image-only, no OCR name
    make_pdf(in_dir / "F10126108.pdf", ["NAME"])    # text layer, empty NAME

    ctx = run_full(in_dir, out, False, lambda m: None, jobs=1)

    assert ctx["names"]["F10126107"] == "SPRING, COMPRESSION"
    assert ctx["names"]["F10126108"] == "PLATE, SIDE"
    assert (out / "F10126106 Test Parent" / "F10126107 SPRING, COMPRESSION"
            / "F10126107.pdf").is_file()


def test_run_full_keeps_text_layer_name_over_bom(tmp_path, make_pdf):
    # Only an OCR-read NAME is a guess: a text-layer drawing keeps its own
    # title-block NAME even when a parent's parts list spells it differently.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 PARENT SPELLING",
        "NAME",
        "Test Parent",
    ])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])

    ctx = run_full(in_dir, out, False, lambda m: None, jobs=1)

    assert ctx["names"]["F10126107"] == "Child part"
    assert (out / "F10126106 Test Parent" / "F10126107 Child part"
            / "F10126107.pdf").is_file()


def test_run_incremental_adopts_stored_orphan(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)
    assert (out / "_orphans" / "F10126108.pdf").is_file()

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126108 STANDALONE PART",
        "NAME",
        "New assembly",
    ])

    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    new_root = out / "F10126109 New assembly"
    assert (new_root / "F10126109.pdf").is_file()
    assert (new_root / "F10126108 Standalone part" / "F10126108.pdf").is_file()
    assert not (out / "_orphans" / "F10126108.pdf").exists()

    assert list(out.rglob("F10126106.pdf")) == \
        [out / "F10126106 Test Parent" / "F10126106.pdf"]
    assert len(list(out.rglob("F10126107.pdf"))) == 1

    text = "\n".join(logged)
    assert re.search(r"New PDFs scanned:\s+2", text)
    assert re.search(r"PDF copies written:\s+2", text)
    assert "Retired 1 orphan copy(ies) from _orphans/ (adopted into tree)" in text


def test_run_incremental_copies_organized_child_under_new_nonroot(tmp_path, make_pdf):
    # New non-root N references already-organized C: the copy must land under
    # N's new folder too, not just under C's original parent (every claimant
    # gets its own copy). Previously only new ROOTS routed organized children
    # through _place_above_organized_children; non-roots silently skipped them.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126110 MIDDLE ASSEMBLY",
        "NAME",
        "New root",
    ])
    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD PART",
        "NAME",
        "Middle assembly",
    ])

    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    middle = out / "F10126109 New root" / "F10126110 Middle assembly"
    assert (middle / "F10126110.pdf").is_file()
    assert (middle / "F10126107 Child part" / "F10126107.pdf").is_file()
    # The original parent keeps its copy.
    assert (out / "F10126106 Test Parent" / "F10126107 Child part"
            / "F10126107.pdf").is_file()


def _write_organized_newer_rev(make_pdf, out):
    folder = out / "F10126109 B Assy"
    folder.mkdir(parents=True)
    return make_pdf(folder / "F10126109_B.pdf", ["NAME", "Rev B assembly"])


def test_run_incremental_failed_archive_keeps_parked_orphan(tmp_path, make_pdf,
                                                            monkeypatch):
    # The parked _orphans/ PDF is the only copy of the older revision; the
    # top-level arrival supersedes the organized _B copy. A failed archive
    # copy must not retire the parked copy (regression: intent-based retire
    # deleted the last copy).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_organized_newer_rev(make_pdf, out)
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    parked = make_pdf(orphans_dir / "F10126109.pdf", ["NAME", "Old rev"])
    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Old rev"])
    make_pdf(in_dir / "F10126150.pdf", ["NAME", "Unrelated new part"])

    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        if Path(fsrc.name).name == "F10126109.pdf":
            raise OSError("locked")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert parked.is_file()
    assert not (out / "_superseded" / "F10126109.pdf").exists()
    assert "WARNING: F10126109: copy failed" in "\n".join(logged)


def test_run_incremental_archived_superseded_orphan_retires(tmp_path, make_pdf):
    # Control for the failed-archive case: once the archive copy lands, the
    # parked copy is still retired (the normal flow is preserved).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_organized_newer_rev(make_pdf, out)
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    arrived = make_pdf(in_dir / "F10126109.pdf", ["NAME", "Old rev"])
    parked = orphans_dir / "F10126109.pdf"
    parked.write_bytes(arrived.read_bytes())
    make_pdf(in_dir / "F10126150.pdf", ["NAME", "Unrelated new part"])

    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert (out / "_superseded" / "F10126109.pdf").is_file()
    assert not parked.exists()
    assert "Retired 1 orphan copy(ies)" in "\n".join(logged)


def test_run_incremental_no_new_pdf_retires_archived_parked_orphan(tmp_path, make_pdf):
    # The only candidate is a parked orphan that is older than the organized
    # _B revision: it gets archived, then the no-new fast path must still
    # retire the parked copy instead of leaving it reported forever.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_organized_newer_rev(make_pdf, out)
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    arrived = make_pdf(in_dir / "F10126109.pdf", ["NAME", "Old rev"])
    parked = orphans_dir / "F10126109.pdf"
    parked.write_bytes(arrived.read_bytes())

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert (out / "_superseded" / "F10126109.pdf").is_file()
    assert not parked.exists()
    assert "Retired 1 orphan copy(ies)" in "\n".join(logged)
    assert ctx["orphans"] == []


def test_run_incremental_in_place_keeps_parked_orphan(tmp_path, make_pdf):
    # In-place run (output IS the input folder): the orphan's own source PDF
    # sits at the output root, so scan_output_tree listed it under "tree" and
    # retirement deleted the parked copy as "adopted" although nothing was
    # placed (the log said 0 copies written).
    folder = tmp_path / "in"
    folder.mkdir()
    _write_standalone(make_pdf, folder)
    run_full(folder, folder, False, lambda msg: None, jobs=1)
    parked = folder / "_orphans" / "F10126108.pdf"
    assert parked.is_file()

    logged = []
    ctx = run_incremental(folder, folder, False, logged.append, jobs=1)

    assert parked.is_file()
    assert "Retired" not in "\n".join(logged)
    assert ctx["orphans"] == ["F10126108"]
    assert ctx["counters"]["copies"] == 0
    assert (folder / "F10126108.pdf").is_file()  # original untouched


def test_run_incremental_stray_root_pdf_does_not_retire_orphan(tmp_path, make_pdf):
    # A stray PDF at a separate --output root is not a placed copy: it must
    # not vouch for (and delete) an unrelated parked orphan.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "Real part"])
    stray = make_pdf(out / "F10126150.pdf", ["NAME", "Stray part"])
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir()
    parked = orphans_dir / "F10126150.pdf"
    parked.write_bytes(stray.read_bytes())

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert parked.is_file()
    assert "Retired" not in "\n".join(logged)
    assert "F10126150" in ctx["orphans"]


def test_run_incremental_dry_run_reports_planned_orphan_retirement(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)
    assert (out / "_orphans" / "F10126108.pdf").is_file()

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126108 STANDALONE PART",
        "NAME",
        "New assembly",
    ])

    logged = []
    run_incremental(in_dir, out, True, logged.append, jobs=1)

    text = "\n".join(logged)
    assert "[DRY-RUN] retire orphan copy:" in text
    assert "F10126108" in text
    # Dry-run touches nothing on disk.
    assert (out / "_orphans" / "F10126108.pdf").is_file()
    assert not (out / "F10126109 New assembly").exists()


def test_run_full_returns_structured_ctx(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)

    ctx = run_full(in_dir, out, True, lambda msg: None, jobs=1)

    assert set(ctx) == {"counters", "missing", "chk", "orphans", "roots",
                        "used_on_mismatches", "used_on_bugs",
                        "titleblock_mismatches", "scanned", "watermarks",
                        "names", "placement_refused", "skipped_roots"}
    assert ctx["counters"] == {"scanned": 3, "roots": 1, "copies": 3,
                               "cycles": 0, "warnings": 0}
    assert ctx["skipped_roots"] == []
    assert ctx["missing"] == []
    assert ctx["chk"] == []
    assert ctx["orphans"] == ["F10126108"]
    assert ctx["roots"] == [("F10126106", [])]
    assert ctx["used_on_mismatches"] == []
    assert ctx["used_on_bugs"] == []
    assert ctx["names"]["F10126106"] == "Test Parent"
    assert ctx["names"]["F10126107"] == "Child part"
    assert ctx["names"]["F10126108"] == "Standalone part"


def test_run_full_warnings_count_is_structured(tmp_path, make_pdf, monkeypatch):
    # Extraction issues are counted from the scan results, not by matching
    # log text: each page-capped PDF contributes exactly one warning.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    monkeypatch.setattr(extraction, "MAX_PDF_PAGES", 0)

    ctx = run_full(in_dir, out, True, lambda msg: None, jobs=1)

    assert ctx["counters"]["warnings"] == 2


def test_run_incremental_warnings_count_is_structured(tmp_path, make_pdf,
                                                      monkeypatch):
    # Organized scan + new-PDF scan each contribute their own issues.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_organized_newer_rev(make_pdf, out)
    _write_standalone(make_pdf, in_dir)
    monkeypatch.setattr(extraction, "MAX_PDF_PAGES", 0)

    ctx = run_incremental(in_dir, out, False, lambda msg: None, jobs=1)

    assert ctx["counters"]["warnings"] == 2


def test_run_incremental_returns_structured_ctx(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126108 STANDALONE PART",
        "NAME",
        "New assembly",
    ])

    ctx = run_incremental(in_dir, out, False, lambda msg: None, jobs=1)

    assert set(ctx) == {"counters", "missing", "chk", "orphans", "roots",
                        "used_on_mismatches", "used_on_bugs",
                        "titleblock_mismatches", "scanned", "watermarks",
                        "names", "placement_refused", "skipped_roots"}
    assert ctx["counters"] == {"scanned": 2, "roots": 2, "copies": 2,
                               "cycles": 0, "warnings": 0}
    assert ctx["skipped_roots"] == []
    assert ctx["missing"] == []
    assert ctx["chk"] == []
    assert ctx["orphans"] == []
    # Whole-tree roots, exactly as a full run over the same tree would report.
    assert ctx["roots"] == [("F10126106", []), ("F10126109", [])]
    assert ctx["used_on_mismatches"] == [("F10126109", "F10126108", [])]
    assert ctx["used_on_bugs"] == []
    assert ctx["names"]["F10126108"] == "Standalone part"
    assert ctx["names"]["F10126109"] == "New assembly"


def test_run_incremental_per_run_cap_skips_only_oversized_roots(
        tmp_path, make_pdf, monkeypatch):
    # The cap is per run, not per place_files call, and it degrades
    # gracefully: two roots with two copies each exceed a cap of 3, so the
    # largest (stem order breaks the tie) is skipped and reported while the
    # other is still placed.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 SECOND CHILD", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == [("F10126106", 2)]
    # The kept root landed in the tree; the skipped one never did.
    assert (out / "F10126109 Parent two" / "F10126109.pdf").is_file()
    assert (out / "F10126109 Parent two" / "F10126110 Second child"
            / "F10126110.pdf").is_file()
    assert not list(out.rglob("F10126106*.pdf"))
    text = "\n".join(logged)
    assert "placement refused for 1 oversized root(s), placing 1 of 2" in text
    assert "skipped oversized root F10126106 (2 copies planned)" in text
    assert "Roots skipped (oversized): 1" in text


def test_run_incremental_refused_before_supersede_swaps(tmp_path, make_pdf,
                                                         monkeypatch):
    # The cap is checked before _incremental_supersede: a refused batch must
    # not have swapped revisions or moved folders already. The refusal is
    # partial now (the kept root is still placed), but swaps stay skipped
    # while anything is over cap.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    organized_dir = out / "F10126106 Old parent"
    organized_dir.mkdir(parents=True)
    make_pdf(organized_dir / "F10126106.pdf", ["NAME", "Old parent"])
    # Input: the superseding revision A plus two roots (2 copies each).
    make_pdf(in_dir / "F10126106_A.pdf", ["NAME", "Old parent"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 CHILD PART", "NAME", "Parent one"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Child one"])
    make_pdf(in_dir / "F10126111.pdf", [
        "FERMI PART LIST", "F10126112 CHILD PART", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126112.pdf", ["NAME", "Child two"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == [("F10126109", 2)]
    # No swap, no archive: the old organized copy stands. Bounded orphan
    # parking still runs under a partial refusal, so the superseding
    # revision waits in _orphans/ for a later run to swap it in.
    assert (organized_dir / "F10126106.pdf").is_file()
    assert (out / "_orphans" / "F10126106_A.pdf").is_file()
    assert not (out / "_superseded").exists()
    # The dropped root never landed, but the kept one still placed.
    assert not (out / "F10126109 Parent one").exists()
    assert (out / "F10126111 Parent two" / "F10126111.pdf").is_file()
    assert "supersede skipped" in "\n".join(logged)


def test_run_incremental_refused_dry_run_skips_orphan_retirement(tmp_path,
                                                                 make_pdf,
                                                                 monkeypatch):
    # A skipped adopter must not log orphan retirement for an adoption that
    # never happened (the dry-run planned set excludes skipped roots). Here
    # the adopter loses the cap tie-break, so the parked copy stays put.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    make_pdf(orphans_dir / "F10126108.pdf", ["NAME", "Parked part"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126108 PARKED PART", "NAME", "Adopter"])
    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST", "F10126111 CHILD PART", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126111.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 2)
    logged = []

    ctx = run_incremental(in_dir, out, True, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert "[DRY-RUN] retire orphan copy" not in "\n".join(logged)
    assert (orphans_dir / "F10126108.pdf").is_file()


def test_run_full_cap_skips_only_oversized_roots(tmp_path, make_pdf,
                                                   monkeypatch):
    # Full mode degrades the same way: the over-cap root is skipped and
    # reported while the rest of the tree is still built.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 SECOND CHILD", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    ctx = run_full(in_dir, out, True, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == [("F10126106", 2)]
    text = "\n".join(logged)
    assert "placement refused for 1 oversized root(s), placing 1 of 2" in text
    assert "Roots skipped (oversized): 1" in text


def test_run_full_refused_name_plan_reports_no_placed_roots(tmp_path, make_pdf,
                                                             monkeypatch):
    # A name-plan refusal (over-cap path count) places nothing yet skips no
    # individual root as oversized, so a filter built only from skipped roots
    # would list every root in the Roots sheet and the ROOTS KPI although the
    # tree is empty.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    monkeypatch.setattr("fermi_organizer.runmodes.plan_folder_names",
                        lambda *args, **kwargs: None)
    logged = []

    ctx = run_full(in_dir, out, True, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == []
    assert ctx["roots"] == []
    assert ctx["counters"]["roots"] == 0
    assert "Root assemblies:     0" in "\n".join(logged)


def test_run_full_root_skipped_by_a_guard_is_not_reported_placed(
        tmp_path, make_pdf, monkeypatch):
    # place_files can skip a whole root subtree (a symlinked/junction ancestor
    # on the planned folder, a failed mkdir). Taking `kept` as the placed set
    # would list that root as an assembly of the tree and keep its PDFs out of
    # the unplaced report, although nothing was copied.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    logged = []

    def fake_place(*args, placed_out=None, **kwargs):
        return 0

    monkeypatch.setattr("fermi_organizer.runmodes.place_files", fake_place)

    ctx = run_full(in_dir, out, True, logged.append, jobs=1)

    assert ctx["roots"] == []
    assert ctx["counters"]["roots"] == 0
    text = "\n".join(logged)
    assert "--- Unplaced PDFs (2) ---" in text


def test_run_full_all_roots_refused_is_a_placement_refusal(
        tmp_path, make_pdf, monkeypatch):
    # When a guard refuses every root, the run copied none of its own PDFs.
    # placement_refused stayed False because it only tracked the cap, so the
    # CLI exited 0 as if the tree had been built.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    monkeypatch.setattr(fsops, "_is_dir_link",
                        lambda path: path.name == "F10126106 Test Parent")
    logged = []

    ctx = run_full(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["roots"] == []
    assert not (out / "F10126106 Test Parent").exists()
    text = "\n".join(logged)
    assert "--- Unplaced PDFs (2) ---" in text


def test_run_full_copy_failure_surfaces_in_the_unplaced_report(
        tmp_path, make_pdf, monkeypatch):
    # Reachability alone says the child belongs to a placed root, so a copy
    # that failed used to vanish from the Unplaced report although no file of
    # it reached the tree.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    real_copy = fsops._copy_atomic

    def flaky(src, dst, root):
        if Path(src).name == "F10126107.pdf":
            raise OSError("disk full")
        return real_copy(src, dst, root)

    monkeypatch.setattr(fsops, "_copy_atomic", flaky)
    logged = []
    run_full(in_dir, out, False, logged.append, jobs=1)

    text = "\n".join(logged)
    assert "--- Unplaced PDFs (1) ---" in text
    assert "  F10126107" in text


def test_run_full_skipped_root_exclusive_child_reported_unplaced(
        tmp_path, make_pdf, monkeypatch):
    # Reachability for the unplaced report uses kept roots only: a child
    # exclusive to a skipped root is never copied, so it must surface in
    # "Unplaced PDFs" instead of vanishing from the report.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 SECOND CHILD", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    run_full(in_dir, out, True, logged.append, jobs=1)

    text = "\n".join(logged)
    # The skipped root itself plus its exclusive child: both PDFs are
    # missing from the tree, while the kept subtree is placed.
    assert "--- Unplaced PDFs (2) ---" in text
    block = text.split("--- Unplaced PDFs (2) ---")[1]
    assert "\n  F10126106\n" in block
    assert "\n  F10126107\n" in block
    assert "F10126110" not in block


def test_run_incremental_partial_dry_run_credits_kept_placements(
        tmp_path, make_pdf, monkeypatch):
    # Partial refusal still reports adoptions under kept roots: the adopter
    # wins the cap tie-break here, so its orphan adoption is planned.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    make_pdf(orphans_dir / "F10126108.pdf", ["NAME", "Parked part"])
    make_pdf(in_dir / "F10126113.pdf", [
        "FERMI PART LIST", "F10126108 PARKED PART", "NAME", "Adopter"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 CHILD PART", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Second child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    ctx = run_incremental(in_dir, out, True, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == [("F10126109", 2)]
    assert "[DRY-RUN] retire orphan copy" in "\n".join(logged)
    assert (orphans_dir / "F10126108.pdf").is_file()


def test_run_incremental_full_refusal_places_and_parks_nothing(
        tmp_path, make_pdf, monkeypatch):
    # Cap below every root's count: all placeable roots drop, so nothing is
    # placed and standalone roots are not even parked - the old full-refusal
    # shape is preserved (only bounded archive copies may run).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 1)
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["skipped_roots"] == [("F10126106", 2)]
    # Only placed roots are the tree's top-level assemblies: the cap dropped
    # the one root this run had, so the Roots sheet and the ROOTS KPI name a
    # folder that was never created.
    assert ctx["roots"] == []
    assert ctx["counters"]["roots"] == 0
    assert not any(out.rglob("*.pdf"))
    text = "\n".join(logged)
    assert "placing 0 of 1" in text
    assert "Root assemblies:     0" in text
    # Nothing was placed and nothing was parked, so the batch's PDFs - the
    # skipped root, its exclusive child and the standalone a full refusal
    # never parks - surface under Unplaced instead of vanishing from the report.
    assert "--- Unplaced PDFs (3) ---" in text
    block = text.split("--- Unplaced PDFs (3) ---")[1]
    assert "\n  F10126106\n" in block
    assert "\n  F10126107\n" in block
    assert "\n  F10126108\n" in block


def test_run_incremental_skipped_root_matches_full_mode_roots_and_unplaced(
        tmp_path, make_pdf, monkeypatch):
    # An over-cap incremental run used to report every merged root - including
    # one whose folder was never created - in the Roots sheet and the ROOTS
    # KPI, and logged no Unplaced section at all, so the PDFs the cap stranded
    # appeared nowhere. Full mode reports place_files' placed_roots and the
    # stranded stems; the two modes must agree.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126105.pdf", [
        "FERMI PART LIST", "F10126106 FIRST CHILD", "F10126107 SECOND CHILD",
        "NAME", "Big parent"])
    make_pdf(in_dir / "F10126106.pdf", ["NAME", "First child"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Second child"])
    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST", "F10126111 KEPT CHILD", "NAME", "Small parent"])
    make_pdf(in_dir / "F10126111.pdf", ["NAME", "Kept child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 4)
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["skipped_roots"] == [("F10126105", 3)]
    assert ctx["roots"] == [("F10126110", [])]
    assert ctx["counters"]["roots"] == 1
    live = sorted(str(p.relative_to(out)) for p in out.rglob("*.pdf"))
    assert live == [
        str(Path("F10126110 Small parent") / "F10126110.pdf"),
        str(Path("F10126110 Small parent") / "F10126111 Kept child" / "F10126111.pdf"),
    ]
    text = "\n".join(logged)
    assert "Root assemblies:     1" in text
    assert "--- Unplaced PDFs (3) ---" in text
    block = text.split("--- Unplaced PDFs (3) ---")[1]
    for stem in ("F10126105", "F10126106", "F10126107"):
        assert f"\n  {stem}\n" in block
    assert "F10126110" not in block

    full = run_full(in_dir, tmp_path / "out_full", False, lambda m: None, jobs=1)

    assert full["roots"] == ctx["roots"]
    assert full["counters"]["roots"] == ctx["counters"]["roots"]
    full_live = sorted(str(p.relative_to(tmp_path / "out_full"))
                       for p in (tmp_path / "out_full").rglob("*.pdf"))
    assert full_live == live


def test_run_incremental_all_roots_refused_is_a_placement_refusal(
        tmp_path, make_pdf):
    # Same tree state as test_run_full_all_roots_refused_is_a_placement_refusal,
    # without the monkeypatch: a regular file sits where the root's folder goes,
    # so every copy fails. The refusal flag used to track only the fan-out cap,
    # so the CLI exited 0 over an empty tree while full mode exited 2.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    (out / "F10126106 Test Parent").write_text("not a folder", encoding="utf-8")
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert not any(out.rglob("*.pdf"))
    # Parity with full mode: a root whose every copy met a guard is not a
    # top-level assembly, and its PDFs surface under Unplaced.
    assert ctx["roots"] == []
    assert ctx["counters"]["roots"] == 0
    text = "\n".join(logged)
    assert "FAILED 2 copy(ies)" in text
    assert "--- Unplaced PDFs (2) ---" in text


def test_run_incremental_parking_only_is_not_a_refusal(tmp_path, make_pdf):
    # The backstop keys on roots handed to placement, not on total_copies: a
    # BOM-less standalone root never reaches place_files (it is parked), so a
    # parking-only run stays a normal run.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_standalone(make_pdf, in_dir)
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is False
    assert (out / "_orphans" / "F10126108.pdf").is_file()


def _write_numbered_pair(make_pdf, folder, n, label):
    """A parent whose BOM lists one child, on stems unique per `n`."""
    parent = f"F1013{1000 + n:04d}"
    child = f"F1013{2000 + n:04d}"
    make_pdf(folder / f"{parent}.pdf", [
        "FERMI PART LIST", f"{child} CHILD {label}", "NAME", f"Parent {label}"])
    make_pdf(folder / f"{child}.pdf", ["NAME", f"Child {label}"])
    return parent, child


def test_incremental_reuses_unchanged_organized_extractions(tmp_path, make_pdf,
                                                            monkeypatch):
    # A delta re-reads the organized tree so its report stays whole-tree, but
    # an unchanged tree copy costs a stat instead of a PyMuPDF open plus OCR:
    # the second delta re-extracts only what the first one placed.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    for n in range(12):
        _write_numbered_pair(make_pdf, in_dir, n, f"part {n}")
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    # A first delta seeds the cache from the 24 organized drawings.
    make_pdf(in_dir / "F10129999.pdf", ["NAME", "First delta part"])
    calls = _count_org_task(monkeypatch)
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)
    assert len(calls) == 24

    make_pdf(in_dir / "F10129998.pdf", ["NAME", "Second delta part"])
    calls.clear()
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    # The 24 unchanged copies came from the cache; at most the drawings this
    # run placed are opened (they became organized during it).
    assert len(calls) <= 2
    text = "\n".join(logged)
    # The report is still whole-tree: one BOM line per organized drawing.
    assert text.count(" BOM row(s), ") == 24


def test_incremental_reextracts_a_changed_organized_copy(tmp_path, make_pdf,
                                                         monkeypatch):
    # A stale record can never decide placement: a tree copy whose bytes moved
    # is re-extracted even though its stem and path are unchanged.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    # Seed the cache.
    _write_standalone(make_pdf, in_dir)
    calls = _count_org_task(monkeypatch)
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)
    assert "F10126107.pdf" in calls

    child_copy = (out / "F10126106 Test Parent" / "F10126107 Child part"
                  / "F10126107.pdf")
    assert child_copy.is_file()
    make_pdf(child_copy, ["NAME", "Child part", "NOTE", "changed bytes"])
    # A new drawing, so this delta is not the zero-count early exit.
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Later part"])
    calls.clear()
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    # Only the changed copy: its unchanged parent still comes from the cache.
    assert sorted(calls) == ["F10126107.pdf"]


def test_org_cache_is_not_written_by_a_dry_run(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    _write_standalone(make_pdf, in_dir)
    cache = out / ".fermi_organizer_org_cache.json"

    run_incremental(in_dir, out, True, lambda m: None, jobs=1)

    assert not cache.exists()

    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert cache.is_file()


def test_org_cache_corrupt_entry_is_reextracted_not_a_crash(
        tmp_path, make_pdf):
    # A record whose stored result is not survey_task's ten-field shape is
    # corrupt: replaying it would raise in the unpack, so it must be treated
    # as a miss (re-extraction), never as a wrong report.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    # Seed the cache.
    _write_standalone(make_pdf, in_dir)
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)
    cache = out / ".fermi_organizer_org_cache.json"
    raw = json.loads(cache.read_text(encoding="utf-8"))
    raw["stems"]["F10126107"]["result"] = []
    cache.write_text(json.dumps(raw), encoding="utf-8")

    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Later part"])
    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    # The corrupt record was re-extracted, and its decisions are reported.
    assert any(line.startswith("  F10126107: ") and " BOM row(s), " in line
               for line in logged)
    assert ctx["placement_refused"] is False
    assert not any("WARNING: organized-extraction cache" in line for line in logged)


def test_cached_organized_ocr_event_still_lists_the_drawing_as_scanned(
        tmp_path, make_pdf, monkeypatch):
    # An image-only organized drawing is recorded as scanned by _scan_organized
    # through OCR.events, not by its extraction result. A cache hit skips the
    # open, so the stored OCR event must be replayed or the Scanned sheet (and
    # the OCR-named NAME vote) loses the drawing on every warm run.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(in_dir / "F10126107.pdf"))
    doc.close()
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    # Seed the cache.
    _write_standalone(make_pdf, in_dir)
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Later part"])
    # The run-scoped OCR context outlives an in-process run, so its events and
    # memos would otherwise answer for the tree copy no matter what the cache
    # replay does. Reset them: only a replay keyed the way doc_key keys events
    # can put the drawing back on the Scanned list.
    extraction.OCR.reset(enabled=False)
    calls = _count_org_task(monkeypatch)
    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert "F10126107.pdf" not in calls
    assert ("F10126107", [1]) in ctx["scanned"]
    # Replayed, not re-read: the drawing is listed, but its cached event adds
    # no OCR-report line (or seconds) to a run that did not OCR it.
    assert extraction.OCR.events
    assert not any("f10126107" in line.lower()
                   for line in extraction.OCR.report_lines())


def test_run_incremental_precheck_ignores_phantom_cycle_fanout(
        tmp_path, make_pdf, monkeypatch):
    # A two-cycle explodes the unbroken path count past any small cap, but
    # the pre-check fits the cycle-broken graph (like placement does), so a
    # healthy cyclic pair is placed instead of refused. The break is logged
    # once, by the merged-graph pass - the silent pre-break adds no lines.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Cyclic parent"])
    make_pdf(in_dir / "F10126107.pdf", [
        "FERMI PART LIST", "F10126106 PARENT PART", "NAME", "Cyclic child"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 3)
    logged = []

    ctx = run_incremental(in_dir, out, True, logged.append, jobs=1)

    assert ctx["placement_refused"] is False
    assert ctx["skipped_roots"] == []
    assert ctx["counters"]["cycles"] == 1
    text = "\n".join(logged)
    assert text.count("CYCLE BREAK") == 1
    assert "supersede skipped" not in text


def test_run_full_rerun_excludes_own_output_tree(tmp_path, make_pdf):
    # A second full run against the same in-input output folder must not
    # re-index the previously placed tree as input (any custom name, not
    # just top-level "Output/"): no duplicate-stem noise, same plan.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = in_dir / "Organizer Output"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    logged = []
    ctx = run_full(in_dir, out, True, logged.append, jobs=1)

    text = "\n".join(logged)
    assert "duplicate stem(s)" not in text
    assert "under the output tree" in text
    assert ctx["counters"]["copies"] == 2
    assert ctx["skipped_roots"] == []


def test_run_incremental_no_new_pdfs_returns_ctx(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    ctx = run_incremental(in_dir, out, False, lambda msg: None, jobs=1)

    assert ctx["counters"] == {"scanned": 0, "roots": 0, "copies": 0,
                               "cycles": 0, "warnings": 0}
    assert ctx["missing"] == []
    assert ctx["orphans"] == []
    assert ctx["roots"] == []
    assert ctx["used_on_mismatches"] == []
    assert ctx["used_on_bugs"] == []
    assert ctx["names"] == {}


def test_run_full_watermarked_new_revision_is_used(tmp_path, make_pdf):
    # Full run: clean B and watermarked C in one input folder. Revision
    # ranking picks C (the watermark rule is same-revision only).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_B.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Part B"])
    make_pdf(in_dir / "F10126106_C.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Part C",
              "PRELIMINARY"])

    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    live = [p for p in out.rglob("F10126106*.pdf")
            if p.parent.name != "_superseded"]
    assert len(live) == 1
    assert live[0].name == "F10126106_C.pdf"
    assert (out / "_superseded" / "F10126106_B.pdf").is_file()
    assert ctx["watermarks"] == [("F10126106_C", "watermark text: PRELIMINARY")]


def test_run_incremental_watermarked_new_revision_is_used(tmp_path, make_pdf):
    # A newer revision (C) that is watermarked still supersedes the clean B:
    # the watermark rule only chooses between copies of the SAME revision.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_B.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Part B"])
    run_full(in_dir, out, False, lambda msg: None, jobs=1)
    assert (out / "F10126106 Part B" / "F10126106_B.pdf").is_file()

    make_pdf(in_dir / "F10126106_C.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Part C",
              "PRELIMINARY"])
    ctx = run_incremental(in_dir, out, False, lambda msg: None, jobs=1)

    live = [p for p in out.rglob("F10126106*.pdf")
            if p.parent.name != "_superseded"]
    assert len(live) == 1
    assert live[0].name == "F10126106_C.pdf"          # watermarked C used
    assert (out / "_superseded" / "F10126106_B.pdf").is_file()
    assert ctx["watermarks"] == [("F10126106_C", "watermark text: PRELIMINARY")]


def test_run_full_superseded_revision(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Base part"])
    make_pdf(in_dir / "F10126107_A.pdf", ["NAME", "Revision A part"])

    logged = []
    run_full(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    assert "Found 1 superseded revision(s) - will be placed in _superseded/" in text
    assert (out / "_superseded" / "F10126107.pdf").is_file()
    assert sorted(p.name for p in (out / "_superseded").iterdir()) == \
        ["F10126107.pdf"]

    live = [p for p in out.rglob("F10126107*.pdf")
            if p.parent.name != "_superseded"]
    assert len(live) == 1
    assert live[0].name == "F10126107_A.pdf"


def test_run_full_coincident_used_on_is_not_a_bug(tmp_path, make_pdf):
    # Parent BOM lists the child AND the child's USED ON names the parent:
    # consistent, so no USED ON bug and no extra placement edge.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)

    logged = []
    ctx = run_full(in_dir, tmp_path / "out", True, logged.append, jobs=1)

    assert ctx["used_on_bugs"] == []
    assert "USED ON bugs" not in "\n".join(logged)


def test_run_full_used_on_bug_is_reported_not_placed(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    # P's BOM lists C; C's USED ON names Q; Q's BOM lists R (Q is a root).
    # C's USED ON (Q) is a bug: Q's BOM does not list C, so C is placed only
    # under P (BOM) and the USED ON mismatch is reported.
    make_pdf(in_dir / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent P"])
    make_pdf(in_dir / "F10126107.pdf",
             ["NAME", "Child C", "USED ON", "F10126108"])
    make_pdf(in_dir / "F10126108.pdf",
             ["FERMI PART LIST", "F10126109 LEAF PART", "NAME", "Parent Q"])
    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Leaf R"])

    logged = []
    ctx = run_full(in_dir, tmp_path / "out", True, logged.append, jobs=1)
    text = "\n".join(logged)

    assert ctx["used_on_bugs"] == [("F10126108", "F10126107")]
    assert "USED ON bugs (1)" in text
    assert "F10126107: USED ON F10126108 but F10126108 BOM does not list it" in text


def test_run_full_reports_watermark(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent",
              "PRELIMINARY"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])

    ctx = run_full(in_dir, tmp_path / "out", True, lambda msg: None, jobs=1)

    assert ctx["watermarks"] == [("F10126106", "watermark text: PRELIMINARY")]


def test_run_full_reports_scanned_pdf(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(in_dir / "F10126108.pdf"))
    doc.close()

    ctx = run_full(in_dir, tmp_path / "out", True, lambda msg: None, jobs=1)

    assert ("F10126108", [1]) in ctx["scanned"]
    assert ctx["watermarks"] == []


def test_run_full_prefers_clean_same_revision_duplicate(tmp_path, make_pdf):
    # Same stem in two subfolders: the shallowest (a_wm, watermarked) wins the
    # index, but the clean copy must be used in the tree and the watermarked
    # one archived in _superseded/.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a_wm").mkdir()
    (in_dir / "z_clean").mkdir()
    wm = make_pdf(in_dir / "a_wm" / "F10126106.pdf",
                  ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent",
                   "PRELIMINARY"])
    clean = make_pdf(in_dir / "z_clean" / "F10126106.pdf",
                     ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])

    out = tmp_path / "out"
    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    placed = out / "F10126106 Parent" / "F10126106.pdf"
    assert placed.is_file()
    assert placed.read_bytes() == clean.read_bytes()
    archived = out / "_superseded" / "F10126106.pdf"
    assert archived.is_file()
    assert archived.read_bytes() == wm.read_bytes()
    assert ctx["watermarks"] == []


def test_run_full_prefers_text_copy_over_scanned_duplicate(tmp_path, make_pdf):
    # Both copies clean; the shallowest is image-only (blank = scanned). The
    # text-layer twin must win so BOM/NAME are extracted exactly - with OCR
    # off the scanned copy would yield no BOM and orphan the whole subtree.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a_scan").mkdir()
    (in_dir / "z_text").mkdir()
    make_pdf(in_dir / "a_scan" / "F10126106.pdf", [])
    text = make_pdf(in_dir / "z_text" / "F10126106.pdf",
                    ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Test Parent"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part", "USED ON", "F10126106"])

    out = tmp_path / "out"
    logged = []
    ctx = run_full(in_dir, out, False, logged.append, jobs=1)

    placed = out / "F10126106 Test Parent" / "F10126106.pdf"
    assert placed.is_file()
    assert placed.read_bytes() == text.read_bytes()
    # BOM came from the text twin: the child is placed, not orphaned.
    assert (out / "F10126106 Test Parent" / "F10126107 Child part" /
            "F10126107.pdf").is_file()
    # Losing clean copies stay ignored in the input - never archived.
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert not (out / "_orphans" / "F10126106.pdf").exists()
    assert ctx["watermarks"] == []
    assert "replaced by text-layer" in "\n".join(logged)


def test_run_full_watermark_clean_beats_text_layer(tmp_path, make_pdf):
    # Decision: watermark-clean dominates. The shallowest is a watermarked
    # text-layer copy, the loser is a clean scanned copy - clean wins even
    # though the text layer would extract better. Regression pin: a future
    # text-first ranking must not flip this.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a_wm_text").mkdir()
    (in_dir / "z_scan").mkdir()
    wm_text = make_pdf(in_dir / "a_wm_text" / "F10126106.pdf",
                       ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent",
                        "PRELIMINARY"])
    scanned = make_pdf(in_dir / "z_scan" / "F10126106.pdf", [])

    out = tmp_path / "out"
    logged = []
    ctx = run_full(in_dir, out, False, logged.append, jobs=1)

    # Watermarked text copy archived; clean scanned copy chosen - it has no
    # extractable BOM (OCR off in tests), so it parks in _orphans/.
    archived = out / "_superseded" / "F10126106.pdf"
    assert archived.is_file()
    assert archived.read_bytes() == wm_text.read_bytes()
    parked = out / "_orphans" / "F10126106.pdf"
    assert parked.is_file()
    assert parked.read_bytes() == scanned.read_bytes()
    assert not (out / "F10126106 Parent").exists()
    assert ctx["watermarks"] == []
    assert "replaced by non-watermarked" in "\n".join(logged)


def test_run_full_all_watermarked_prefers_text_over_scanned(tmp_path, make_pdf):
    # Nuance: NO clean copy exists - both are watermarked. Text-layer still
    # beats scanned within the watermarked tier (rank: watermark > text >
    # shallowest), and nothing is archived because no clean copy exists.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a_scan_wm").mkdir()
    (in_dir / "z_text_wm").mkdir()
    make_pdf(in_dir / "a_scan_wm" / "F10126106.pdf", ["PRELIMINARY"])
    text_wm = make_pdf(in_dir / "z_text_wm" / "F10126106.pdf",
                       ["FERMI PART LIST", "F10126107 CHILD PART", "NAME",
                        "Test Parent", "PRELIMINARY"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part", "USED ON", "F10126106"])

    out = tmp_path / "out"
    logged = []
    ctx = run_full(in_dir, out, False, logged.append, jobs=1)

    placed = out / "F10126106 Test Parent" / "F10126106.pdf"
    assert placed.is_file()
    assert placed.read_bytes() == text_wm.read_bytes()
    # All copies watermarked: best-ranked one used as-is, nothing archived.
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert ctx["watermarks"] == [("F10126106", "watermark text: PRELIMINARY")]
    assert "replaced by text-layer" in "\n".join(logged)


def test_run_full_uses_watermarked_when_no_clean_copy(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    (in_dir / "a_wm").mkdir()
    (in_dir / "b_wm").mkdir()
    wm1 = make_pdf(in_dir / "a_wm" / "F10126106.pdf",
                   ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent",
                    "PRELIMINARY"])
    make_pdf(in_dir / "b_wm" / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent",
              "PRELIMINARY"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])

    out = tmp_path / "out"
    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    placed = out / "F10126106 Parent" / "F10126106.pdf"
    assert placed.is_file()
    assert placed.read_bytes() == wm1.read_bytes()
    # No clean copy exists, so the watermarked one is used as-is and the
    # redundant duplicate is not archived.
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert ctx["watermarks"] == [("F10126106", "watermark text: PRELIMINARY")]


def test_run_incremental_prefers_clean_same_revision_duplicate(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    (in_dir / "a_wm").mkdir()
    (in_dir / "z_clean").mkdir()
    wm = make_pdf(in_dir / "a_wm" / "F10126108.pdf",
                  ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "New assy",
                   "PRELIMINARY"])
    clean = make_pdf(in_dir / "z_clean" / "F10126108.pdf",
                     ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "New assy"])

    ctx = run_incremental(in_dir, out, False, lambda msg: None, jobs=1)

    placed = out / "F10126108 New assy" / "F10126108.pdf"
    assert placed.is_file()
    assert placed.read_bytes() == clean.read_bytes()
    archived = out / "_superseded" / "F10126108.pdf"
    assert archived.is_file()
    assert archived.read_bytes() == wm.read_bytes()
    assert ctx["watermarks"] == []


def test_run_incremental_prefers_text_copy_over_scanned_duplicate(tmp_path, make_pdf):
    # Same resolution runs pre-extraction in incremental mode: the shallow
    # scanned copy must not source the new root's BOM.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    (in_dir / "a_scan").mkdir()
    (in_dir / "z_text").mkdir()
    make_pdf(in_dir / "a_scan" / "F10126110.pdf", [])
    text = make_pdf(in_dir / "z_text" / "F10126110.pdf",
                    ["FERMI PART LIST", "F10126111 NEW CHILD PART", "NAME",
                     "New assembly section"])
    make_pdf(in_dir / "F10126111.pdf", ["NAME", "Second child part"])

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    root = out / "F10126110 New assembly section"
    assert (root / "F10126110.pdf").is_file()
    assert (root / "F10126110.pdf").read_bytes() == text.read_bytes()
    assert (root / "F10126111 Second child part" / "F10126111.pdf").is_file()
    assert not (out / "_orphans" / "F10126110.pdf").exists()
    assert not (out / "_superseded" / "F10126110.pdf").exists()
    assert "replaced by text-layer" in "\n".join(logged)
    assert ctx["watermarks"] == []


def test_run_incremental_adopts_parent_bom_name_for_scanned_child(tmp_path, make_pdf):
    # Same rule in incremental mode: a newly added scanned child takes its NAME
    # from the parent's parts list, not from the OCR read.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST",
        "F10126111 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD",
        "NAME",
        "New assembly",
    ])
    make_pdf(in_dir / "F10126111.pdf", [])  # image-only child

    with patch.object(runmodes, "_ocr_named_stems", return_value={"F10126111"}):
        ctx = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert ctx["names"]["F10126111"] == "NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD"
    assert (out / "F10126110 New assembly"
            / "F10126111 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD"
            / "F10126111.pdf").is_file()


def test_run_incremental_parks_standalone_new_pdf(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Loose part"])

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert (out / "_orphans" / "F10126110.pdf").is_file()
    assert "F10126110" in ctx["orphans"]
    assert "storing in _orphans/" in "\n".join(logged)


def test_incremental_renames_stale_folder_to_parent_bom_name(tmp_path, make_pdf):
    # Re-run scenario: a tree already holds the OCR-spelled folder. An
    # incremental run normalizes it to the parent's parts-list name.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    parent = make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD",
        "NAME",
        "Test Parent",
    ])
    child = make_pdf(in_dir / "F10126107.pdf", [])  # image-only child

    # Pre-existing tree with the OCR-spelled folder name, byte-identical to the
    # input (so both PDFs count as already organized).
    stale = out / "F10126106 Test Parent" / "F10126107 -CONFLAIL, NUT PLATE, MINI xX OQ"
    stale.mkdir(parents=True)
    (out / "F10126106 Test Parent" / "F10126106.pdf").write_bytes(parent.read_bytes())
    (stale / "F10126107.pdf").write_bytes(child.read_bytes())
    make_pdf(in_dir / "F10126109.pdf", ["NAME", "New assembly"])

    with patch.object(runmodes, "_ocr_named_stems", return_value={"F10126107"}):
        run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert not stale.exists()
    assert (out / "F10126106 Test Parent"
            / "F10126107 NUT PLATE, MINI-CONFLAT, M4 X 0.7 THD"
            / "F10126107.pdf").is_file()


def test_incremental_roots_match_full_mode(tmp_path, make_pdf):
    # A parentless BOM-less standalone is an orphan, never a root: the
    # incremental Roots list/count must match full mode instead of counting
    # every parentless new stem (the internal placement worklist).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)

    full = run_full(in_dir, tmp_path / "out_full", False, lambda m: None, jobs=1)
    incr = run_incremental(in_dir, tmp_path / "out_incr", False,
                           lambda m: None, jobs=1)

    assert full["counters"]["roots"] == 1
    assert incr["counters"]["roots"] == full["counters"]["roots"]
    assert incr["roots"] == full["roots"] == [("F10126106", [])]
    assert incr["orphans"] == full["orphans"] == ["F10126108"]

    # Second phase: an incremental run over an ALREADY ORGANIZED tree must still
    # report the whole tree's roots, not just the arriving stems - a full run
    # over the same input is the reference.
    out = tmp_path / "out_live"
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126108 STANDALONE PART", "NAME", "New assembly"])
    incr2 = run_incremental(in_dir, out, False, lambda m: None, jobs=1)
    full2 = run_full(in_dir, tmp_path / "out_full2", False, lambda m: None, jobs=1)

    assert incr2["roots"] == full2["roots"] == [("F10126106", []), ("F10126109", [])]
    assert incr2["counters"]["roots"] == full2["counters"]["roots"] == 2


def test_swap_revision_counts_only_actual_writes(tmp_path):
    new_pdf = tmp_path / "F10126107_A.pdf"
    new_pdf.write_bytes(b"new")

    # Archive target absent -> archive copy + replacement copy = 2.
    out1 = tmp_path / "out1"
    (out1 / "_superseded").mkdir(parents=True)
    old1 = out1 / "F10126107 Base part" / "F10126107.pdf"
    old1.parent.mkdir()
    old1.write_bytes(b"old")
    _moved, copies = _swap_revision_files([old1], new_pdf, out1 / "_superseded",
                                          out1, False, lambda msg: None)
    assert copies == 2
    assert (out1 / "_superseded" / "F10126107.pdf").read_bytes() == b"old"

    # Archive target already present with identical bytes -> only the
    # replacement copy is written (different bytes suffix instead: C-001).
    out2 = tmp_path / "out2"
    sup2 = out2 / "_superseded"
    sup2.mkdir(parents=True)
    (sup2 / "F10126107.pdf").write_bytes(b"old")
    old2 = out2 / "F10126107 Base part" / "F10126107.pdf"
    old2.parent.mkdir()
    old2.write_bytes(b"old")
    _moved, copies = _swap_revision_files([old2], new_pdf, sup2,
                                          out2, False, lambda msg: None)
    assert copies == 1
    assert (old2.parent / "F10126107_A.pdf").read_bytes() == b"new"
    assert (sup2 / "F10126107.pdf").read_bytes() == b"old"


def test_run_full_processes_hyphen_named_standalone(tmp_path, make_pdf):
    # Real-world export names use hyphens ('F10126108---DWG1'); the canonical
    # stem must reach the context and the parked orphan copy.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126108---DWG1.pdf", ["NAME", "Hyphen part"])

    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    assert (out / "_orphans" / "F10126108---DWG1.pdf").is_file()
    assert ctx["orphans"] == ["F10126108___DWG1"]


def test_run_full_keeps_sibling_sheets_and_their_boms(tmp_path, make_pdf):
    # Sibling sheets of one drawing are not rival revisions: the dropped
    # sheet's BOM children used to surface as orphans and were never placed
    # under the drawing.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD ONE", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD TWO", "NAME", "Sheet two"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])

    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    assert ctx["orphans"] == []
    assert (out / "F10126106 Sheet one" / "F10126106_A___DWG1.pdf").is_file()
    assert (out / "F10126106 Sheet one"
            / "F10126107 Child one" / "F10126107.pdf").is_file()
    assert (out / "F10126106 Sheet two" / "F10126106_A___DWG2.pdf").is_file()
    assert (out / "F10126106 Sheet two"
            / "F10126108 Child two" / "F10126108.pdf").is_file()


def test_run_full_sibling_sheets_nest_under_parent(tmp_path, make_pdf):
    # A drawing referenced by a parent's BOM keeps every sibling sheet: the
    # dropped sheet used to leave the parent missing a child.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126109_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD ONE", "NAME", "Parent one"])
    make_pdf(in_dir / "F10126109_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD TWO", "NAME", "Parent two"])
    make_pdf(in_dir / "F10126107.pdf",
             ["FERMI PART LIST", "F10126109 SHEET ASSY", "NAME", "Child one"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])

    ctx = run_full(in_dir, out, False, lambda msg: None, jobs=1)

    assert ctx["orphans"] == []
    parent = out / "F10126107 Child one"
    assert (parent / "F10126109 Parent one" / "F10126109_A___DWG1.pdf").is_file()
    assert (parent / "F10126109 Parent two" / "F10126109_A___DWG2.pdf").is_file()
    assert (parent / "F10126109 Parent two"
            / "F10126108 Child two" / "F10126108.pdf").is_file()


def test_run_incremental_in_place_picks_up_new_arrivals(tmp_path, make_pdf):
    # Output IS the input: the tree folders live among the originals. New
    # PDFs dropped at the root or in an input subfolder must still be
    # processed (they used to read as "already organized" and were skipped).
    folder = tmp_path / "batch"
    folder.mkdir()
    _write_parent(make_pdf, folder)
    _write_child(make_pdf, folder)
    run_full(folder, folder, False, lambda m: None, jobs=1)
    child_folder = folder / "F10126106 Test Parent" / "F10126107 Child part"
    assert child_folder.is_dir()

    make_pdf(folder / "F10126109.pdf", [
        "FERMI PART LIST", "F10126107 SUB PART", "NAME", "New assembly"])
    sub = folder / "New batch"
    sub.mkdir()
    make_pdf(sub / "F10126150.pdf", ["NAME", "Loose part"])

    run_incremental(folder, folder, False, lambda m: None, jobs=1)

    # The new assembly (its BOM references the organized child) lands at the
    # top level with its own copy of the child; the tree's copy stays.
    new_root = folder / "F10126109 New assembly"
    assert (new_root / "F10126109.pdf").is_file()
    assert (new_root / "F10126107 Child part" / "F10126107.pdf").is_file()
    assert (child_folder / "F10126107.pdf").is_file()
    # The input subfolder was not mistaken for an organized folder.
    assert (sub / "F10126150.pdf").is_file()
    assert (folder / "_orphans" / "F10126150.pdf").is_file()


def test_in_place_tree_copy_shape(tmp_path):
    # Only place_files' own shapes count as organized: the bare stem/base
    # folder or '{base} NAME'. A user folder that merely starts with the base
    # ('F10126107_backup') must not swallow a new PDF as "already organized".
    out = tmp_path / "out"
    (out / "F10126107 Child part").mkdir(parents=True)
    (out / "F10126107").mkdir()
    (out / "F10126107_A___DWG1").mkdir()
    (out / "F10126107_backup").mkdir()
    pdf = out / "x.pdf"

    assert runmodes._in_place_tree_copy(out / "F10126107 Child part" / "x.pdf",
                                        "F10126107", out)
    assert runmodes._in_place_tree_copy(out / "F10126107" / "x.pdf",
                                        "F10126107", out)
    assert runmodes._in_place_tree_copy(out / "F10126107_A___DWG1" / "x.pdf",
                                        "F10126107_A___DWG1", out)
    assert not runmodes._in_place_tree_copy(out / "F10126107_backup" / "x.pdf",
                                            "F10126107", out)
    assert not runmodes._in_place_tree_copy(pdf, "F10126107", out)
    del pdf


def test_run_incremental_cap_charges_multi_claimant_root_per_parent(
        tmp_path, make_pdf, monkeypatch):
    # F10126109 is copied under two organized parents; the fan-out cap must
    # charge its subtree twice, so a cap of 1 refuses it (it used to be
    # charged once and placed).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126109 FUTURE PART", "NAME", "Parent A"])
    make_pdf(in_dir / "F10126108.pdf", [
        "FERMI PART LIST", "F10126109 FUTURE PART", "NAME", "Parent B"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Future part"])
    monkeypatch.setattr("fermi_organizer.fsops.MAX_PLANNED_COPIES", 1)
    ctx = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert ctx["skipped_roots"] and ctx["skipped_roots"][0][0] == "F10126109"
    assert not (out / "F10126106 Parent A" / "F10126109 Future part").exists()
    assert not (out / "F10126108 Parent B" / "F10126109 Future part").exists()


def test_run_incremental_new_child_under_every_organized_parent(tmp_path, make_pdf):
    # Two organized parents both list F10126109 in their BOMs; when the
    # drawing arrives, each claimant's subtree gets its own copy (placing
    # under only the first leaves the other parent's BOM pointing at a
    # missing child).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "F10126109 FUTURE PART",
        "NAME", "Parent A"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])
    make_pdf(in_dir / "F10126108.pdf", [
        "FERMI PART LIST", "F10126109 FUTURE PART", "NAME", "Parent B"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Future part"])
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert (out / "F10126106 Parent A" / "F10126109 Future part"
            / "F10126109.pdf").is_file()
    assert (out / "F10126108 Parent B" / "F10126109 Future part"
            / "F10126109.pdf").is_file()


def test_run_incremental_diamond_child_gets_direct_copy_under_claimant(
        tmp_path, make_pdf):
    # F10126106's BOM lists F10126107 and F10126108 directly; F10126107's BOM
    # lists F10126108. Both arrive in ONE batch: F10126108 must land at its
    # nested path under F10126107 AND directly under F10126106, exactly as a
    # full rebuild (and two separate batches) produce - the tree must not
    # depend on batch grouping.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126107 SUB ASSY", "F10126108 CHILD PART",
        "NAME", "Parent part"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126107.pdf", [
        "FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sub assy"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child part"])
    ctx = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    parent = out / "F10126106 Parent part"
    assert (parent / "F10126107 Sub assy" / "F10126108 Child part"
            / "F10126108.pdf").is_file()
    assert (parent / "F10126108 Child part" / "F10126108.pdf").is_file()
    assert ctx["counters"]["copies"] == 3

    full = tmp_path / "full"
    run_full(in_dir, full, False, lambda m: None, jobs=1)

    def shape(root):
        return sorted(str(p.relative_to(root)) for p in root.rglob("*.pdf"))

    assert shape(out) == shape(full)


def test_run_incremental_failed_swap_places_revision_as_new(tmp_path, make_pdf,
                                                            monkeypatch):
    # A failed supersede swap must not mark the new revision organized: its
    # children used to be placed at the output root and the revision itself
    # was never placed anywhere.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    old_folder = out / "F10126106_A Old assembly"
    old_folder.mkdir(parents=True)
    make_pdf(old_folder / "F10126106_A.pdf", ["NAME", "Old assembly"])
    make_pdf(in_dir / "F10126106_B.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Rev B assembly"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child part"])

    def fail_swap(*a, **k):
        return [], 0

    monkeypatch.setattr("fermi_organizer.runmodes._swap_revision_files", fail_swap)
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    new_folder = out / "F10126106 Rev B assembly"
    assert (new_folder / "F10126106_B.pdf").is_file()
    assert (new_folder / "F10126107 Child part" / "F10126107.pdf").is_file()
    assert not (out / "F10126107 Child part").exists()
    assert any("supersede swap failed" in m for m in logged)


def test_run_incremental_supersede_copies_shared_child(tmp_path, make_pdf):
    # F10126150 lives under two live parents (A and B). The superseding
    # revision C_B lists it; re-homing must copy it under C, not move one
    # of the other parents' copies away.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent A"])
    make_pdf(in_dir / "F10126107.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent B"])
    make_pdf(in_dir / "F10126108_A.pdf", [
        "FERMI PART LIST", "F10126160 OTHER PART", "NAME", "Parent C"])
    make_pdf(in_dir / "F10126150.pdf", ["NAME", "Shared part"])
    make_pdf(in_dir / "F10126160.pdf", ["NAME", "Other part"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    a_copy = out / "F10126106 Parent A" / "F10126150 Shared part" / "F10126150.pdf"
    b_copy = out / "F10126107 Parent B" / "F10126150 Shared part" / "F10126150.pdf"
    assert a_copy.is_file() and b_copy.is_file()

    make_pdf(in_dir / "F10126108_B.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent C rev B"])
    ctx = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    c_copy = (out / "F10126108 Parent C rev B" / "F10126150 Shared part"
              / "F10126150.pdf")
    assert c_copy.is_file()
    assert a_copy.is_file()
    assert b_copy.is_file()
    # The superseded folder is renamed to the name this run's plan gives the
    # real revision (its NAME is now "Parent C rev B"), so the stale spelling
    # cannot survive a batch that way.
    assert not (out / "F10126108 Parent C").exists()
    # Swap (2 copies) + the shared-child copy (1): the summary must count it.
    assert ctx["counters"]["copies"] == 3


def test_run_full_reports_titleblock_mismatches(tmp_path, make_pdf):
    # The drawing's own title block is authoritative: flag stale filename
    # revisions, misnamed files (wrong drawing number), and wrong titles.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A_DWG1.pdf", [
        "UNLESS OTHERWISE SPECIFIED",
        "REV",
        "B",
        "NUMBER",
        "F10126107",
        "SHEET 1 OF 1",
    ])
    make_pdf(in_dir / "F10126108 KIT, SOMETHING ELSE.pdf", [
        "NAME",
        "Completely Different",
        "UNLESS OTHERWISE SPECIFIED",
        "REV",
        "-",
        "NUMBER",
        "F10126108",
        "SHEET 1 OF 1",
    ])

    logged = []
    ctx = run_full(in_dir, out, True, logged.append, jobs=1)

    mism = ctx["titleblock_mismatches"]
    assert ("F10126106_A_DWG1", "number", "F10126106", "F10126107") in mism
    # The misnamed file's filename revision is not also reported.
    assert not any(m[1] == "revision" for m in mism)
    assert ("F10126108", "name", "KIT, SOMETHING ELSE",
            "Completely Different") in mism
    text = "\n".join(logged)
    assert "Title block check (2 mismatch(es))" in text
    assert "F10126106_A_DWG1: revision:" not in text


def test_rekey_misnamed_pure_rules():
    from fermi_organizer.runmodes import _rekey_misnamed

    def run(index, titleblocks, stems):
        logged = []
        out = _rekey_misnamed(index, {}, {}, titleblocks, stems, logged.append)
        return out, logged

    # Misnamed text PDF: re-keyed to the title-block number, adopting its rev.
    index = {"F10126106___DWG1": "a.pdf"}
    tbs = {"F10126106___DWG1": ("F10126106___DWG1", "F10126107", "B", None, False)}
    (index2, _bom, _wm, tbs2, rekeyed), logged = run(index, tbs, set(index))
    assert index2 == {"F10126107_B_DWG1": "a.pdf"}
    assert rekeyed == {"F10126106___DWG1": "F10126107_B_DWG1"}
    assert tbs2["F10126107_B_DWG1"][1] == "F10126107"

    # Scanned PDFs are never re-keyed (OCR number reads are not trusted).
    index = {"F10126106___DWG1": "a.pdf"}
    tbs = {"F10126106___DWG1": ("F10126106___DWG1", "F10126107", "B", None, True)}
    (index2, _b, _w, _t, rekeyed), logged = run(index, tbs, set(index))
    assert index2 == {"F10126106___DWG1": "a.pdf"} and rekeyed == {}

    # The title-block drawing already exists -> keep the filename (report only).
    index = {"F10126106___DWG1": "a.pdf", "F10126107": "b.pdf"}
    tbs = {"F10126106___DWG1": ("F10126106___DWG1", "F10126107", "B", None, False)}
    (index2, _b, _w, _t, rekeyed), logged = run(index, tbs, set(index))
    assert index2 == index and rekeyed == {}
    assert any("keeping filename" in m for m in logged)


def test_run_full_rekey_titleblock_places_under_real_number(tmp_path, make_pdf):
    # The title block is authoritative when --rekey-titleblock is set: the
    # misnamed file is placed under its real drawing number.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A_DWG1.pdf", [
        "UNLESS OTHERWISE SPECIFIED",
        "REV",
        "B",
        "NUMBER",
        "F10126107",
        "SHEET 1 OF 1",
    ])

    logged = []
    ctx = run_full(in_dir, out, False, logged.append, jobs=1, rekey=True)

    assert "misnamed - re-keyed to F10126107_B_DWG1" in "\n".join(logged)
    assert any("F10126107_B_DWG1" in p.name for p in out.rglob("*.pdf"))
    assert not any("F10126106" in p.name for p in out.rglob("*.pdf"))
    # The number/revision disagreements are resolved by the re-key.
    assert not any(m[0] == "F10126106_A_DWG1" for m in ctx["titleblock_mismatches"])


def test_run_incremental_rekey_titleblock_places_under_real_number(tmp_path, make_pdf):
    # The incremental path must wire rekey=True the same way: a NEW misnamed
    # text PDF arriving into an existing tree is re-keyed before extraction
    # and placed (renamed) under its title-block number.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    make_pdf(in_dir / "F10126109_A_DWG1.pdf", [
        "UNLESS OTHERWISE SPECIFIED",
        "REV",
        "B",
        "NUMBER",
        "F10126110",
        "SHEET 1 OF 1",
    ])

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1, rekey=True)

    text = "\n".join(logged)
    assert "misnamed - re-keyed to F10126110_B_DWG1" in text
    assert any("F10126110_B_DWG1" in p.name for p in out.rglob("*.pdf"))
    assert not any("F10126109" in p.name for p in out.rglob("*.pdf"))
    assert not any(m[0] == "F10126109_A_DWG1" for m in ctx["titleblock_mismatches"])


def test_log_summary():
    logged = []
    rows = [
        "--- Summary ---",
        "  PDFs scanned:        5",
        "  Root assemblies:     1",
        "  PDF copies written:  5",
    ]
    _log_summary(rows, logged.append)
    assert logged == rows

    empty_logged = []
    _log_summary([], empty_logged.append)
    assert empty_logged == []

    gen_logged = []
    _log_summary((r for r in ["row1", "row2"]), gen_logged.append)
    assert gen_logged == ["row1", "row2"]

    mixed_logged = []
    _log_summary(["Header", 123, ("Tuple", 1)], mixed_logged.append)
    assert mixed_logged == ["Header", 123, ("Tuple", 1)]


def test_log_unplaced_none_unplaced():
    logged = []
    roots = ["F10126106"]
    children = {"F10126106": {"F10126107"}}
    index = {"F10126106": "p1.pdf", "F10126107": "p2.pdf", "F10126108": "p3.pdf"}
    orphans = ["F10126108"]

    _log_unplaced(roots, children, index, orphans, logged.append)
    assert logged == []


def test_log_unplaced_with_unplaced_items():
    logged = []
    roots = ["F10126106"]
    children = {"F10126106": {"F10126107"}}
    index = {
        "F10126106": "p1.pdf",
        "F10126107": "p2.pdf",
        "F10126108": "p3.pdf",
        "F10126109": "p4.pdf",
        "F10126110": "p5.pdf",
    }
    orphans = ["F10126108"]

    _log_unplaced(roots, children, index, orphans, logged.append)

    text = "\n".join(logged)
    assert "--- Unplaced PDFs (2) ---" in text
    assert "  F10126109" in text
    assert "  F10126110" in text


def test_log_unplaced_handles_multiple_unplaced_sorted():
    logged = []
    roots = []
    children = {}
    index = {"F10126110": "a.pdf", "F10126108": "b.pdf", "F10126109": "c.pdf"}
    orphans = []

    _log_unplaced(roots, children, index, orphans, logged.append)

    assert logged == [
        "--- Unplaced PDFs (3) ---",
        "  F10126108",
        "  F10126109",
        "  F10126110",
        "",
    ]

def _write_organized_nested_child(make_pdf, out):
    # Organized tree: parent folder holding its PDF plus a nested child
    # folder (the shared-leaf shape: F10128174 under F10187622).
    parent_dir = out / "F10126106 Old parent"
    parent_dir.mkdir(parents=True)
    make_pdf(parent_dir / "F10126106.pdf", ["NAME", "Old parent"])
    child_dir = parent_dir / "F10126107 Child part"
    child_dir.mkdir()
    make_pdf(child_dir / "F10126107.pdf", ["NAME", "Child part"])
    return parent_dir, child_dir


def test_place_above_copies_nested_shared_child_to_every_claimant(
        tmp_path, make_pdf):
    # A child nested under a live parent must be COPIED, not moved: the
    # source parent keeps its copy and every new claimant gets one (the
    # F10128174 adoption that hollowed out F10187622 moved instead).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    parent_dir, child_dir = _write_organized_nested_child(make_pdf, out)
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Higher one"])
    make_pdf(in_dir / "F10126111.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Higher two"])
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is False
    # Source intact, both claimants served.
    assert (child_dir / "F10126107.pdf").is_file()
    assert (out / "F10126109 Higher one" / "F10126107 Child part"
            / "F10126107.pdf").is_file()
    assert (out / "F10126111 Higher two" / "F10126107 Child part"
            / "F10126107.pdf").is_file()
    assert "already moved, skipping" not in "\n".join(logged)


def test_place_above_moves_top_level_root_adoption(tmp_path, make_pdf):
    # A top-level organized root claimed by a new parent is still re-homed
    # (moved): leaving the old root folder behind would strand a stale root.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    root_dir = out / "F10126107 Child part"
    root_dir.mkdir()
    make_pdf(root_dir / "F10126107.pdf", ["NAME", "Child part"])
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Higher assembly"])
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is False
    assert not root_dir.exists()
    assert (out / "F10126109 Higher assembly" / "F10126107 Child part"
            / "F10126107.pdf").is_file()


def test_incremental_renames_stale_folder_to_this_runs_plan(tmp_path, make_pdf):
    # A folder an earlier run named for a smaller tree keeps that spelling
    # unless this run renames it. The plan is computed over the merged tree, so
    # normalizing to it is what makes the tree depend on its contents and not
    # on the order the batches arrived in (two trees built from the same two
    # inputs the other way round differed only in these names).
    out = tmp_path / "out"
    out.mkdir()
    stale_parent = out / "F10126106 Stale parent"
    stale_parent.mkdir()
    make_pdf(stale_parent / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    stale_child = stale_parent / "F10126107 Stale child"
    stale_child.mkdir()
    make_pdf(stale_child / "F10126107.pdf", ["NAME", "Child part"])
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    # An unrelated new root: the run needs something to place.
    make_pdf(in_dir / "F10126200.pdf",
             ["FERMI PART LIST", "F10126201 LEAF", "NAME", "Other"])
    make_pdf(in_dir / "F10126201.pdf", ["NAME", "Leaf"])
    logged = []

    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is False
    assert (out / "F10126106 Parent" / "F10126106.pdf").is_file()
    assert (out / "F10126106 Parent" / "F10126107 Child part"
            / "F10126107.pdf").is_file()
    assert not stale_parent.exists()
    assert any("Normalized" in line for line in logged)


def test_incremental_dry_run_logs_stale_rename_without_touching_it(tmp_path, make_pdf):
    out = tmp_path / "out"
    out.mkdir()
    stale = out / "F10126106 Stale parent"
    stale.mkdir()
    make_pdf(stale / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    # The child sits in its own subfolder, exactly like the non-dry sibling
    # above: a drawing directly in the stale folder would make it shared, and a
    # shared folder is never renamed after one of its drawings.
    stale_child = stale / "F10126107 Stale child"
    stale_child.mkdir()
    make_pdf(stale_child / "F10126107.pdf", ["NAME", "Child part"])
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126200.pdf",
             ["FERMI PART LIST", "F10126201 LEAF", "NAME", "Other"])
    make_pdf(in_dir / "F10126201.pdf", ["NAME", "Leaf"])
    logged = []

    run_incremental(in_dir, out, True, logged.append, jobs=1)

    assert stale.exists()
    assert any("[DRY-RUN] rename" in line for line in logged)


def test_place_above_organized_children_mkdir_oserror(tmp_path, make_pdf):
    # Test uncaught OSError handling when creating target_folder in _place_above_organized_children.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    # Add a new higher-level assembly referencing the organized child F10126107.
    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD PART",
        "NAME",
        "Higher assembly",
    ])

    logged = []
    original_mkdir = Path.mkdir

    def mock_mkdir(self, *args, **kwargs):
        if "F10126109" in str(self):
            raise OSError("Mocked permission error")
        return original_mkdir(self, *args, **kwargs)

    with patch.object(Path, "mkdir", autospec=True, side_effect=mock_mkdir):
        run_incremental(in_dir, out, False, logged.append, jobs=1)

    text = "\n".join(logged)
    assert "WARNING: F10126109: mkdir failed" in text
    assert "skipping child moves" in text


def test_titleblock_mismatches_pure_rules():
    logged = []

    # 1. Empty titleblocks dict -> returns empty list, logs nothing
    res = _titleblock_mismatches({}, logged.append)
    assert res == []
    assert logged == []

    # 2. Perfect match -> returns empty list, logs nothing
    tb_match = {
        "F10126106_A_BRACKET": (
            "F10126106_A BRACKET ASSEMBLY",
            "F10126106",
            "A",
            "BRACKET ASSEMBLY",
            False,
        )
    }
    res = _titleblock_mismatches(tb_match, logged.append)
    assert res == []
    assert logged == []

    # 3. Number mismatch only
    tb_num = {
        "F10126106_A": (
            "F10126106_A",
            "F10126107",
            "A",
            "SOME PART",
            False,
        )
    }
    res = _titleblock_mismatches(tb_num, logged.append)
    assert res == [("F10126106_A", "number", "F10126106", "F10126107")]
    assert any("Title block check (1 mismatch(es))" in line for line in logged)
    assert any("F10126106_A: number: filename 'F10126106', title block 'F10126107'" in line for line in logged)

    # 4. Revision mismatches:
    # 4a. Filename revision 'A', title block revision 'B'
    tb_rev1 = {
        "F10126106_A": (
            "F10126106_A",
            "F10126106",
            "B",
            None,
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_rev1, logged.append)
    assert res == [("F10126106_A", "revision", "A", "B")]

    # 4b. Filename no revision, title block revision 'A'
    tb_rev2 = {
        "F10126106": (
            "F10126106",
            "F10126106",
            "A",
            None,
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_rev2, logged.append)
    assert res == [("F10126106", "revision", "-", "A")]

    # 4c. Filename revision 'A', title block revision '-'
    tb_rev3 = {
        "F10126106_A": (
            "F10126106_A",
            "F10126106",
            "-",
            None,
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_rev3, logged.append)
    assert res == [("F10126106_A", "revision", "A", "-")]

    # 4d. Title block revision is None -> no revision mismatch
    tb_rev4 = {
        "F10126106_A": (
            "F10126106_A",
            "F10126106",
            None,
            None,
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_rev4, logged.append)
    assert res == []

    # 4e. Both dash / empty revision -> no mismatch
    tb_rev5 = {
        "F10126106": (
            "F10126106",
            "F10126106",
            "-",
            None,
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_rev5, logged.append)
    assert res == []

    # 5. Name mismatch (no overlapping tokens) vs match (overlapping tokens)
    # 5a. Disjoint name tokens
    tb_name1 = {
        "F10126108": (
            "F10126108 KIT, SOMETHING ELSE",
            "F10126108",
            "-",
            "COMPLETELY DIFFERENT",
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_name1, logged.append)
    assert res == [("F10126108", "name", "KIT, SOMETHING ELSE", "COMPLETELY DIFFERENT")]

    # 5b. Overlapping name tokens
    tb_name2 = {
        "F10126108": (
            "F10126108 BRACKET ASSEMBLY",
            "F10126108",
            "-",
            "ASSEMBLY FRAME",
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_name2, logged.append)
    assert res == []

    # 5c. Filename title tail empty -> no name mismatch
    tb_name3 = {
        "F10126108": (
            "F10126108",
            "F10126108",
            "-",
            "SOME TITLE",
            False,
        )
    }
    logged.clear()
    res = _titleblock_mismatches(tb_name3, logged.append)
    assert res == []

    # 6. Sorting order with multiple stems and multiple mismatch types
    tb_multi = {
        "F10126108": (
            "F10126108 WRONG NAME",
            "F10126108",
            "-",
            "OTHER TITLE",
            False,
        ),
        "F10126106_A": (
            "F10126106_A",
            "F10126107",
            "B",
            None,
            False,
        ),
    }
    logged.clear()
    res = _titleblock_mismatches(tb_multi, logged.append)
    # A number mismatch (misnamed file) suppresses the revision row for the
    # same drawing - the filename revision is meaningless then.
    expected = [
        ("F10126106_A", "number", "F10126106", "F10126107"),
        ("F10126108", "name", "WRONG NAME", "OTHER TITLE"),
    ]
    assert res == expected
    text = "\n".join(logged)
    assert "Title block check (2 mismatch(es))" in text


def test_titleblock_number_mismatch_suppresses_revision_row():
    # A misnamed file reports the number only; its filename revision is
    # meaningless. A correctly-named file still reports its revision.
    misnamed = {"F10126106_A": ("F10126106_A", "F10126107", "B", None, False)}
    logged = []
    res = _titleblock_mismatches(misnamed, logged.append)
    assert res == [("F10126106_A", "number", "F10126106", "F10126107")]
    assert "revision" not in "\n".join(logged)

    named = {"F10126106_A": ("F10126106_A", "F10126106", "B", None, False)}
    res = _titleblock_mismatches(named, lambda m: None)
    assert res == [("F10126106_A", "revision", "A", "B")]


def test_titleblock_scanned_single_char_number_misread_suppressed():
    # A scanned sheet whose OCR number differs from the filename by one glyph is
    # read as an OCR misread, not a misnamed file (the filename is the CAD
    # export name and is authoritative).
    scanned = {"F10134728___DWG1": ("F10134728___DWG1", "F10154728", None, None, True)}
    assert _titleblock_mismatches(scanned, lambda m: None) == []

    # A text-layer read of the same number is exact, so it is still reported.
    text = {"F10134728___DWG1": ("F10134728___DWG1", "F10154728", None, None, False)}
    res = _titleblock_mismatches(text, lambda m: None)
    assert res == [("F10134728___DWG1", "number", "F10134728", "F10154728")]

    # More than one character apart is still a real mismatch, even when scanned.
    far = {"F10134728___DWG1": ("F10134728___DWG1", "F10128174", None, None, True)}
    res2 = _titleblock_mismatches(far, lambda m: None)
    assert res2 == [("F10134728___DWG1", "number", "F10134728", "F10128174")]


def test_incremental_missing_refs_match_full_after_ocr_snap(tmp_path, make_pdf):
    # A BOM misread (F0156241) snaps to the real stem F10156241. Full mode snaps
    # before its missing check; incremental built the organized-drawing missing
    # list from un-snapped BOMs, so the same ref showed up missing only there.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F0156241 CHILD PART", "NAME", "Parent"])
    make_pdf(in_dir / "F10156241.pdf", [
        "FERMI PART LIST", "F10156241", "NAME", "Child"])
    out = tmp_path / "out"

    full = run_full(in_dir, out, False, lambda m: None, jobs=1)

    # A new PDF so the incremental run has work to do and therefore scans the
    # organized tree (with no new PDF it short-circuits and never gets there).
    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST", "F10126110", "NAME", "New part"])
    inc = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert "F0156241" not in {ref for _, ref in full["missing"]}
    assert "F0156241" not in {ref for _, ref in inc["missing"]}


def test_collect_missing_filters_and_reports():
    from fermi_organizer.runmodes import _collect_missing

    boms = {"F10126106": ["F10126107", "F00459093", "FC0003392", "notaref"]}
    logged = []
    missing = _collect_missing(boms, {"F10126106", "F10126107"},
                               {"F00459093": "NUT BACKING PLATE"},
                               "ref(s):", logged.append)
    assert missing == [("F10126106", "F00459093")]
    text = "\n".join(logged)
    assert "Skipped 1 ref(s):" in text
    assert "F10126106 -> F00459093" in text
    assert "NAME F00459093: NUT BACKING PLATE" in text

    # Nothing missing -> no log at all (callers keep their own blank lines).
    logged2 = []
    assert _collect_missing({"S": ["F10126107"]}, {"S", "F10126107"}, {},
                            "ref(s):", logged2.append) == []
    assert logged2 == []


def test_chk_reported_only_when_live_in_tree(tmp_path, make_pdf):
    # A CHK whose base has an approved revision is superseded (archived to
    # _superseded/) and the approved drawing is in the tree, so it is NOT
    # reported. A CHK with no approved counterpart stays live and IS reported.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A_DWG1.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Approved"])
    make_pdf(in_dir / "F10126106__CHK.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Unapproved twin"])
    make_pdf(in_dir / "F10126107__CHK.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Unapproved only"])

    ctx = run_full(in_dir, out, False, lambda m: None, jobs=1)

    assert ctx["chk"] == ["F10126107__CHK"]
    assert (out / "_superseded" / "F10126106__CHK.pdf").is_file()
    assert not (out / "F10126106__CHK.pdf").exists()


def test_incremental_reports_chk_already_live_in_tree(tmp_path, make_pdf):
    # Whole-tree scope: a batch that contains no CHK at all must still report the
    # CHK drawings sitting live in the tree.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126107__CHK.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Unapproved only"])
    full = run_full(in_dir, out, False, lambda m: None, jobs=1)
    assert full["chk"] == ["F10126107__CHK"]

    make_pdf(in_dir / "F10126109.pdf", ["NAME", "New arrival"])
    incr = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert incr["chk"] == ["F10126107__CHK"]


def test_incremental_stops_reporting_chk_once_approved_arrives(tmp_path, make_pdf):
    # The approved revision arriving in a later batch supersedes the organized
    # CHK, so the next run stops reporting it - the approved drawing is now in
    # the tree and there is nothing to fetch from Teamcenter.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126107__CHK.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Unapproved only"])
    full = run_full(in_dir, out, False, lambda m: None, jobs=1)
    assert full["chk"] == ["F10126107__CHK"]

    make_pdf(in_dir / "F10126107_A_DWG1.pdf",
             ["FERMI PART LIST", "F10126108 CHILD", "NAME", "Now approved"])
    incr = run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    assert incr["chk"] == []


def test_incremental_copies_new_child_under_organized_claimant(tmp_path, make_pdf):
    # Batch 1 organizes parent A, whose BOM claims C - but C is not there yet, so
    # it is reported missing and A's subtree has no child.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10190001.pdf", [
        "FERMI PART LIST", "F10190003 SHARED CHILD", "NAME", "Parent A"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    # Batch 2 brings C together with a SECOND parent B that also claims it. C is
    # not a batch root (it has an in-batch parent), but A is an organized
    # claimant, so C must be copied under A as well as under B. Without that the
    # tree depends on the order the batches arrived in.
    make_pdf(in_dir / "F10190002.pdf", [
        "FERMI PART LIST", "F10190003 SHARED CHILD", "NAME", "Parent B"])
    make_pdf(in_dir / "F10190003.pdf", ["NAME", "Shared child"])
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    copies = sorted(str(p.relative_to(out)) for p in out.rglob("F10190003.pdf"))
    assert len(copies) == 2, copies
    assert any(c.startswith("F10190001") for c in copies)
    assert any(c.startswith("F10190002") for c in copies)


def test_run_modes_sweep_leftover_supersede_staging(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    _write_standalone(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)

    stale = out / "F10126106 Test Parent" / "F10126106.pdf.supersede_tmp.4242"
    stale.write_bytes(b"partial")

    # Dry-run reports the leftover but must not touch the tree.
    logged = []
    run_full(in_dir, out, True, logged.append, jobs=1)
    assert stale.is_file()
    assert any("[DRY-RUN] remove leftover supersede staging" in m for m in logged)

    # A real run clears it (incremental path wired the same way).
    logged.clear()
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    assert not stale.exists()
    assert any("removed leftover supersede staging" in m for m in logged)
def test_adopted_copy_estimate_counts_nested_excludes_moved(tmp_path):
    # Adopted-copy estimates charge nested organized children per root but
    # not top-level ones (re-homed by move, not copy).
    out = tmp_path / "out"
    nested_parent = out / "LiveParent"
    nested_child = nested_parent / "F10126107 Child"
    nested_child.mkdir(parents=True)
    (nested_child / "F10126107.pdf").write_bytes(b"%PDF")
    # Strays ride along in copytree, so the cap estimate counts files on
    # disk, not just indexed PDFs.
    (nested_child / "Thumbs.db").write_bytes(b"x")
    top_child = out / "F10126108 Top"
    top_child.mkdir(parents=True)
    (top_child / "F10126108.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [nested_child / "F10126107.pdf"],
                 "F10126108": [top_child / "F10126108.pdf"]}
    est = runmodes._adopted_copy_estimate(
        ["NEWR"], {"NEWR": ["MIDR"], "MIDR": []},
        {"MIDR": ["F10126107", "F10126108"]}, organized, out)
    assert est == {"NEWR": 2}
def test_adopted_copy_estimate_counts_diamond_paths(tmp_path):
    # The adoption pass copies per placed folder instance, not per stem: a
    # diamond (D under both B and C) copies D's organized children twice, and
    # the cap estimate must match or the cap can be exceeded.
    out = tmp_path / "out"
    child = out / "LiveParent" / "F10126107 Child"
    child.mkdir(parents=True)
    (child / "F10126107.pdf").write_bytes(b"%PDF")
    (child / "extra.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    children = {"NEWR": ["MIDB", "MIDC"], "MIDB": ["MIDD"], "MIDC": ["MIDD"],
                "MIDD": []}
    est = runmodes._adopted_copy_estimate(
        ["NEWR"], children, {"MIDD": ["F10126107"]}, organized, out)
    assert est == {"NEWR": 4}


def test_adopted_copy_estimate_top_level_moves_once(tmp_path):
    # A top-level folder is moved by its first claimant and copied by the
    # rest: two roots claiming one 3-PDF top-level child estimate 0 + 3.
    out = tmp_path / "out"
    child = out / "F10126107 Child"
    child.mkdir(parents=True)
    for name in ("F10126107.pdf", "extra1.pdf", "extra2.pdf"):
        (child / name).write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    est = runmodes._adopted_copy_estimate(
        ["NEWR1", "NEWR2"], {"NEWR1": [], "NEWR2": []},
        {"NEWR1": ["F10126107"], "NEWR2": ["F10126107"]}, organized, out)
    assert est == {"NEWR1": 0, "NEWR2": 3}


def test_adopted_copy_estimate_multi_placement_scales(tmp_path):
    # A root placed under two organized parents adopts twice: the first
    # placement moves the top-level child, the second copies it.
    out = tmp_path / "out"
    child = out / "F10126107 Child"
    child.mkdir(parents=True)
    (child / "F10126107.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    est = runmodes._adopted_copy_estimate(
        ["NEWR1"], {"NEWR1": []}, {"NEWR1": ["F10126107"]}, organized, out,
        weights={"NEWR1": 2})
    assert est == {"NEWR1": 1}


def test_adopted_copy_estimate_diamond_top_level_moves_once(tmp_path):
    # Diamond (D under both B and C) claiming a top-level folder: two
    # placed instances, first moves, second copies -> 1 copy.
    out = tmp_path / "out"
    child = out / "F10126107 Child"
    child.mkdir(parents=True)
    (child / "F10126107.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    children = {"NEWR": ["MIDB", "MIDC"], "MIDB": ["MIDD"], "MIDC": ["MIDD"],
                "MIDD": []}
    est = runmodes._adopted_copy_estimate(
        ["NEWR"], children, {"MIDD": ["F10126107"]}, organized, out)
    assert est == {"NEWR": 1}


def test_adopted_copy_estimate_diamond_top_level_multi_root(tmp_path):
    # Two roots sharing one top-level child, first via a diamond (2 paths):
    # first-sorted-root order matches placement, so R1 copies once (2-1)
    # and R2 copies its single instance.
    out = tmp_path / "out"
    child = out / "F10126107 Child"
    child.mkdir(parents=True)
    (child / "F10126107.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    children = {"NEWR1": ["MIDB", "MIDC"], "MIDB": ["MIDD"],
                "MIDC": ["MIDD"], "MIDD": [], "NEWR2": ["MIDD2"],
                "MIDD2": []}
    est = runmodes._adopted_copy_estimate(
        ["NEWR1", "NEWR2"], children,
        {"MIDD": ["F10126107"], "MIDD2": ["F10126107"]}, organized, out)
    assert est == {"NEWR1": 1, "NEWR2": 1}


def test_adopted_copy_estimate_weights_scale_diamond_top_level(tmp_path):
    # Multi-placement root (weights=2) with a diamond (2 paths) claiming a
    # top-level folder: 4 instances, first moves, rest copy -> 3 copies.
    out = tmp_path / "out"
    child = out / "F10126107 Child"
    child.mkdir(parents=True)
    (child / "F10126107.pdf").write_bytes(b"%PDF")
    organized = {"F10126107": [child / "F10126107.pdf"]}
    children = {"NEWR1": ["MIDB", "MIDC"], "MIDB": ["MIDD"],
                "MIDC": ["MIDD"], "MIDD": []}
    est = runmodes._adopted_copy_estimate(
        ["NEWR1"], children, {"MIDD": ["F10126107"]}, organized, out,
        weights={"NEWR1": 2})
    assert est == {"NEWR1": 3}


def test_adopted_copy_estimate_follows_supersede_moves(tmp_path):
    # Supersede child moves relocate a nested organized folder without
    # updating `organized`: the estimate must follow moved_dirs, else it
    # counts zero files (rglob of the vanished path) while adoption copies
    # the relocated tree and the post-swap cap fit undercounts.
    out = tmp_path / "out"
    new_home = out / "F10126200 New" / "F10126107 Child"
    new_home.mkdir(parents=True)
    (new_home / "F10126107.pdf").write_bytes(b"%PDF")
    (new_home / "extra.pdf").write_bytes(b"%PDF")
    old_folder = out / "LiveParent" / "F10126107 Child"
    organized = {"F10126107": [old_folder / "F10126107.pdf"]}
    moved_dirs = {old_folder: new_home}
    est = runmodes._adopted_copy_estimate(
        ["NEWR"], {"NEWR": []}, {"NEWR": ["F10126107"]},
        organized, out, moved_dirs=moved_dirs)
    assert est == {"NEWR": 2}
    # Without the relocation map the vanished path falls back to the
    # indexed tally (the stray is missed, but the cap cannot undercount
    # to zero).
    est_stale = runmodes._adopted_copy_estimate(
        ["NEWR"], {"NEWR": []}, {"NEWR": ["F10126107"]},
        organized, out)
    assert est_stale == {"NEWR": 1}
def test_run_incremental_rehomes_top_level_child_of_new_nonroot(tmp_path, make_pdf):
    # A top-level organized root claimed by a new non-root is re-homed
    # (moved, not copied): no stale root folder is left behind, and later
    # claimants resolve the new home.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126107.pdf", [
        "FERMI PART LIST",
        "F10126108 LONELY PART",
        "NAME",
        "Child assembly",
    ])
    run_full(in_dir, out, False, lambda msg: None, jobs=1)
    assert (out / "F10126107 Child assembly").is_dir()

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST",
        "F10126110 MIDDLE ASSEMBLY",
        "NAME",
        "New root",
    ])
    make_pdf(in_dir / "F10126110.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD ASSEMBLY",
        "NAME",
        "Middle assembly",
    ])

    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)

    middle = out / "F10126109 New root" / "F10126110 Middle assembly"
    assert (middle / "F10126107 Child assembly" / "F10126107.pdf").is_file()
    assert not (out / "F10126107 Child assembly").exists()


def test_adopt_one_moves_skipped_past_max_path(tmp_path, make_pdf, monkeypatch):
    # shutil.move has no length guard: adopting a deep tree under a long
    # parent must skip up front like copies do, not create over-limit paths.
    from fermi_organizer import runmodes as _rm
    monkeypatch.setattr(_rm, "MAX_PATH", 100)
    out = tmp_path / "out"
    top = out / "F10126107 Child assembly"
    top.mkdir(parents=True)
    make_pdf(top / "F10126107.pdf", ["NAME", "Child assembly"])
    organized = {"F10126107": [top / "F10126107.pdf"]}
    logged = []
    copies, moves = _rm._adopt_one_org_child(
        "F10126107", out / "NewParent", organized, {}, out, False,
        logged.append)
    assert (copies, moves) == (0, 0)
    assert any("path too long" in m for m in logged)
    assert top.is_dir()


def test_adopt_one_copy_branch_skipped_past_max_path(tmp_path, make_pdf,
                                                     monkeypatch):
    # The copy branch (nested child) shares the same up-front MAX_PATH guard
    # as the move branch: an over-limit descendant is skipped, never copied.
    import shutil as _shutil

    from fermi_organizer import runmodes as _rm
    monkeypatch.setattr(_rm, "MAX_PATH", 100)
    out = tmp_path / "out"
    nested = out / "LiveParent" / "F10126107 Child"
    nested.mkdir(parents=True)
    make_pdf(nested / "F10126107.pdf", ["NAME", "Child assembly"])
    organized = {"F10126107": [nested / "F10126107.pdf"]}

    calls = []
    monkeypatch.setattr(_shutil, "copytree",
                        lambda *a, **k: calls.append((a, k)))
    logged = []
    copies, moves = _rm._adopt_one_org_child(
        "F10126107", out / "NewParent", organized, {}, out, False,
        logged.append)
    assert (copies, moves) == (0, 0)
    assert calls == []
    assert any("path too long" in m for m in logged)
    assert not (out / "NewParent").exists()


def test_run_incremental_keeps_prior_batch_names(tmp_path, make_pdf):
    # Batch-1 names must survive into batch-2's workbook context: shortened
    # folders lose them from the tree fallback, so the incremental scan
    # carries organized names forward (newer extraction still wins).
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda msg: None, jobs=1)
    _write_standalone(make_pdf, in_dir)

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)

    assert ctx["names"].get("F10126106") == "Test Parent"
    assert ctx["names"].get("F10126107") == "Child part"


def test_snap_bom_votes_rekeys_a_near_miss_reference():
    # A description read from a scanned parent is filed under the raw ref; the
    # BOM snap corrects the ref, so the vote must follow it or the child never
    # finds the name for its folder.
    votes = {"F0156241": Counter({"CHILD PART": 1, "OTHER NAME": 1})}
    logged = []

    runmodes._snap_bom_votes(votes, {"F10156241_A_DWG1"}, logged.append)

    assert list(votes) == ["F10156241"]
    assert votes["F10156241"]["CHILD PART"] == 1
    assert any("corrected to" in msg for msg in logged)


def test_snap_bom_votes_leaves_a_matching_reference_alone():
    votes = {"F10156241": Counter({"CHILD PART": 1})}

    runmodes._snap_bom_votes(votes, {"F10156241_A_DWG1"}, lambda msg: None)

    assert list(votes) == ["F10156241"]


def test_sweep_repair_staging_only_touches_its_own_tree(tmp_path):
    # The registry is keyed by tree: a concurrent repair on another output must
    # keep its staged candidates while it places them.
    tree_a, tree_b = tmp_path / "a", tmp_path / "b"
    tree_a.mkdir()
    tree_b.mkdir()
    staged_a, staged_b = tmp_path / "stage-a", tmp_path / "stage-b"
    staged_a.mkdir()
    staged_b.mkdir()
    runmodes._register_staging(tree_a, staged_a)
    runmodes._register_staging(tree_b, staged_b)

    logged = []
    runmodes.sweep_repair_staging(tree_a, logged.append)

    assert not staged_a.exists()
    assert staged_b.exists()
    runmodes.sweep_repair_staging(tree_b, logged.append)
    assert not staged_b.exists()
    assert runmodes._REPAIR_STAGING == {}


def test_no_new_ctx_carries_every_run_context_key(tmp_path):
    # The run context is hand-built in three places; only the full and
    # incremental-final builders were pinned. A key added to RunContext and
    # those two left the no-new-PDF early exit short, and cli._refresh_workbook
    # subscripts ctx[...] directly - a blank workbook sheet, exit 0.
    from fermi_organizer.runmodes import RunContext, _incremental_no_new_ctx

    ctx = _incremental_no_new_ctx({}, [], tmp_path, 0, 0, lambda m: None)

    assert set(ctx) == set(RunContext.__annotations__)


def test_graph_edges_builds_one_stem_index(monkeypatch):
    # The quadratic matcher comes back the moment a loop builds its index inside
    # the loop, so pin the count: one index per reference set, not per value.
    from fermi_organizer import runmodes

    built = []
    real = runmodes.StemIndex

    def counting(stems):
        built.append(len(stems))
        return real(stems)

    monkeypatch.setattr(runmodes, "StemIndex", counting)
    boms = {f"F{10126000 + i:08d}": [f"F{10126002 + i:08d}"] for i in range(50)}
    stems = set(boms) | {f"F{10126002 + i:08d}" for i in range(50)}

    runmodes._graph_edges(boms, stems)

    assert built == [len(stems)]


def test_incremental_refuses_before_mutating_when_the_plan_would_explode(
        tmp_path, make_pdf, monkeypatch):
    # The planning bound is checked before supersede swaps and before any move:
    # a refused run must not mutate the tree (the invariant the copy cap already
    # honours). Shrink both knobs so a small tree trips it, and put a pending
    # supersede in the batch - without the pre-supersede check the old revision
    # would be archived and the new one placed.
    from fermi_organizer import runmodes

    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    # A placed root with its own child, so the pending revision swap below is a
    # swap of a LIVE organized drawing (a BOM-less drawing would be parked in
    # _orphans instead and prove nothing about supersede order).
    make_pdf(src / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 LEAF PART", "NAME", "PART ONE"])
    make_pdf(src / "F10126107.pdf", ["NAME", "LEAF PART"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    folder = next(p for p in out.iterdir()
                  if p.is_dir() and p.name.startswith("F10126106"))
    hand = folder.with_name(folder.name + " HAND")
    folder.rename(hand)

    # A newer revision of a placed drawing plus a claimed child: both would
    # mutate the tree if the refusal came after the supersede block.
    make_pdf(src / "F10126106_A.pdf", ["NAME", "PART ONE"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Child part"])
    monkeypatch.setattr(runmodes, "MAX_PLANNED_COPIES", 1)
    monkeypatch.setattr(runmodes, "PLAN_PLACEMENT_FACTOR", 1)
    lines = []

    ctx = run_incremental(src, out, False, lines.append, jobs=1)

    assert ctx["placement_refused"] is True
    assert ctx["counters"]["copies"] == 0
    assert hand.is_dir()                       # nothing renamed
    assert not list(out.rglob("F10197062.pdf"))  # nothing placed
    assert not (out / "_superseded").exists()  # nothing archived
    assert any(p.name == "F10126106.pdf" for p in out.rglob("*.pdf"))
    assert any("planning bound" in line for line in lines)


def test_repair_reports_manual_review_when_the_plan_would_explode(
        tmp_path, make_pdf, monkeypatch):
    # Repair has no supersede pair to prove, but its over-bound branch must
    # report for manual review (exit 2) and leave the tree alone.
    from fermi_organizer import runmodes
    from fermi_organizer.runmodes import run_repair

    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Child part"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)
    before = sorted(p.relative_to(out).as_posix() for p in out.rglob("*.pdf"))

    monkeypatch.setattr(runmodes, "MAX_PLANNED_COPIES", 1)
    monkeypatch.setattr(runmodes, "PLAN_PLACEMENT_FACTOR", 1)
    lines = []

    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)

    assert ctx["repair_required"] is True
    assert ctx["repair"]["moved"] == 0 and ctx["repair"]["removed"] == 0
    assert any("planning bound" in entry for entry in ctx["repair"]["review"])
    assert sorted(p.relative_to(out).as_posix()
                  for p in out.rglob("*.pdf")) == before


def test_incremental_places_a_branchy_bom_cycle_instead_of_refusing(
        tmp_path, make_pdf):
    # The planning bound counts the cycle-broken graph, like the plan does. An
    # unbroken branchy cycle is counted to TREE_MAX_DEPTH with every step
    # multiplied, which refused batches full mode places (76-digit count).
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126100.pdf",
             ["NAME", "ROOT", "FERMI PART LIST", "F10126101 A PART"])
    make_pdf(src / "F10126101.pdf",
             ["NAME", "A PART", "FERMI PART LIST", "F10126102 B PART",
              "F10126103 C PART"])
    make_pdf(src / "F10126102.pdf",
             ["NAME", "B PART", "FERMI PART LIST", "F10126101 A PART"])
    make_pdf(src / "F10126103.pdf",
             ["NAME", "C PART", "FERMI PART LIST", "F10126101 A PART"])

    out = tmp_path / "out"
    lines = []
    ctx = run_incremental(src, out, False, lines.append, jobs=1)

    assert ctx["placement_refused"] is False
    assert ctx["counters"]["cycles"] >= 1
    assert ctx["counters"]["copies"] >= 4
    assert not any("planning bound" in line for line in lines)


def test_resolve_moved_folder_stops_before_a_reused_destination(tmp_path):
    # A -> Y then B -> A: B's new home is A, not the original A's Y. A repeated
    # lookup would follow the stale A -> Y mapping into the wrong tree.
    a = tmp_path / "A"
    y = tmp_path / "Y"
    b = tmp_path / "B"
    moved = {a: y, b: a}

    assert runmodes._resolve_moved_folder(b, moved) == a
    assert runmodes._resolve_moved_folder(a, moved) == y


def test_incremental_supersede_stops_after_a_failed_swap(tmp_path, monkeypatch):
    # A failed archive leaves its old stem live; later swaps would run against
    # the pre-check graph that assumed it was gone. They are deferred instead.
    old1 = tmp_path / "old1.pdf"
    old2 = tmp_path / "old2.pdf"
    new1 = tmp_path / "new1.pdf"
    new2 = tmp_path / "new2.pdf"
    organized = {"F10126106": [old1], "F10126107": [old2]}
    new_index = {"F10126106_A": new1, "F10126107_A": new2}
    new_stems = set(new_index)
    org_stems = set(organized)
    calls = []

    def fake_swap(old_paths, new_pdf, *args, **kwargs):
        calls.append(new_pdf.name)
        return (False, 0) if new_pdf.name == "new1.pdf" else (True, 0)

    monkeypatch.setattr(runmodes, "_swap_revision_files", fake_swap)
    moved_dirs, _moves, _copies, _all_stems, swapped = \
        runmodes._incremental_supersede(
            [("F10126106_A", "F10126106"), ("F10126107_A", "F10126107")],
            organized, {"F10126106": [], "F10126107": []}, {},
            {"F10126106_A": [], "F10126107_A": []}, {}, new_index,
            new_stems, org_stems, set(), tmp_path / "_superseded", tmp_path,
            False, lambda m: None, 0)

    assert calls == ["new1.pdf"]
    assert swapped == []
    assert moved_dirs == {}
    assert set(organized) == {"F10126106", "F10126107"}
    assert set(new_index) == {"F10126106_A", "F10126107_A"}


def test_incremental_normalizes_nested_renames_before_adopting_child(
        tmp_path, make_pdf):
    # Parent and child both carry hand-edited names; the child stem sorts first,
    # so the old stem-order pass renamed it before its ancestor and left
    # moved_dirs pointing inside the ancestor's old path. The later adoption of
    # the child under a new root then logged "already moved, skipping".
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126900.pdf",
             ["FERMI PART LIST", "F10126100 CHILD PART", "NAME", "PARENT ASSY"])
    make_pdf(src / "F10126100.pdf", ["NAME", "CHILD PART"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    parent = next(p for p in out.iterdir()
                  if p.is_dir() and p.name.startswith("F10126900"))
    parent = parent.rename(parent.with_name("F10126900 HAND"))
    child = next(p for p in parent.iterdir()
                 if p.is_dir() and p.name.startswith("F10126100"))
    child.rename(child.with_name("F10126100 HAND"))

    src2 = tmp_path / "in2"
    src2.mkdir()
    make_pdf(src2 / "F10127000.pdf",
             ["FERMI PART LIST", "F10126100 CHILD PART", "NAME", "NEW ROOT"])
    logged = []
    run_incremental(src2, out, False, logged.append, jobs=1)

    assert (out / "F10126900 PARENT ASSY" / "F10126100 CHILD PART"
            / "F10126100.pdf").is_file()
    assert (out / "F10127000 NEW ROOT" / "F10126100 CHILD PART"
            / "F10126100.pdf").is_file()
    assert not any("already moved, skipping" in line and "F10126100" in line
                   for line in logged)


def test_incremental_walk_bound_uses_post_swap_stems(tmp_path, make_pdf,
                                                     monkeypatch):
    # A base-number reference exact-matches the plain organized stem; the
    # incoming revision's subtree must still be visible to the pre-supersede
    # bound, and the run must refuse before archiving the old revision.
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10126106 CHILD PART", "NAME", "PARENT"])
    make_pdf(src / "F10126106.pdf", ["NAME", "CHILD"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    src2 = tmp_path / "in2"
    src2.mkdir()
    make_pdf(src2 / "F10126106_A.pdf",
             ["FERMI PART LIST", "F10126107 A PART", "F10126108 B PART",
              "NAME", "CHILD"])
    make_pdf(src2 / "F10126107.pdf", ["NAME", "A PART"])
    make_pdf(src2 / "F10126108.pdf", ["NAME", "B PART"])
    monkeypatch.setattr(runmodes, "MAX_PLANNED_COPIES", 2)
    monkeypatch.setattr(runmodes, "PLAN_PLACEMENT_FACTOR", 1)
    seen = []
    real_count = runmodes.planned_copy_count

    def spy(children, roots):
        seen.append((set(children), set(roots)))
        return real_count(children, roots)

    monkeypatch.setattr(runmodes, "planned_copy_count", spy)
    logged = []
    ctx = run_incremental(src2, out, False, logged.append, jobs=1)

    assert ctx["placement_refused"] is True
    # Post-swap the incoming revision hangs off the organized parent; only the
    # old pre-fix graph made it a separate root.
    assert seen and "F10126106_A" not in seen[0][1]
    assert not (out / "_superseded").exists()
    assert any(p.name == "F10126106.pdf" for p in out.rglob("*.pdf"))
    assert any("planning bound" in line for line in logged)


def test_titleblock_mismatches_accepts_two_letter_revisions():
    # Review finding: a one-character gate reported every AA..ZZ drawing as
    # carrying no revision, so each two-letter revision produced a phantom
    # "revision: - vs AA" row while graph.revision_rank ranks AA as 27.
    logged = []
    tb = {
        "F10187622_AA": ("F10187622_AA", "F10187622", "AA", "MAGNET", False),
        "F10187622_ZZ": ("F10187622_ZZ", "F10187622", "ZZ", "MAGNET", False),
        "F10187622_A": ("F10187622_A", "F10187622", "A", "MAGNET", False),
    }
    assert _titleblock_mismatches(tb, logged.append) == []

    # The real mismatch is still reported for a two-letter revision.
    tb["F10187622_AA"] = ("F10187622_AA", "F10187622", "AB", "MAGNET", False)
    assert _titleblock_mismatches(tb, logged.append) == [
        ("F10187622_AA", "revision", "AA", "AB"),
    ]


def test_full_finalize_excludes_skipped_roots_from_context():
    # A root refused by fit_roots_within_cap was never placed, so it must not
    # appear in the Roots sheet or the ROOTS KPI as a top-level assembly.
    from fermi_organizer.runmodes import _full_finalize

    ctx = _full_finalize(
        roots=["F10126106", "F10126107"], children={"F10126106": ["F10126107"]},
        index={"F10126106": None, "F10126107": None},
        orphans=[], removed=[], total_copies=0, warning_count=0, unmatched=[],
        chk_stems=[], used_on_of={}, used_mism=[], used_on_bugs=[],
        tb_mismatches=[], watermarks={}, names_of={}, bom_names={},
        log=lambda m: None, refused=True, skipped=[("F10126106", 1)])

    assert [r for r, _ in ctx["roots"]] == ["F10126107"]
    assert ctx["counters"]["roots"] == 1


def test_log_previous_report_read_failure_is_a_warning(tmp_path, monkeypatch):
    class _LockedReport:
        name = "organize_fermi_report.txt"

        def read_text(self, *args, **kwargs):
            raise OSError("file is locked by another process")

    monkeypatch.setattr(runmodes, "find_latest_report", lambda out: _LockedReport())
    logged = []
    runmodes._log_previous_report(tmp_path, logged.append)
    assert any("could not read previous report" in line for line in logged)


def test_finish_repair_promotions_keeps_the_source_when_unlink_fails(
        tmp_path, monkeypatch):
    stem = "F10126106"
    live = tmp_path / stem / f"{stem}.pdf"
    live.parent.mkdir()
    live.write_bytes(b"%PDF live")
    src = tmp_path / "_superseded" / f"{stem}.pdf"
    src.parent.mkdir()
    src.write_bytes(b"%PDF live")

    real_unlink = Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if self == src:
            raise OSError("held open")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    logged = []
    removed = runmodes._finish_repair_promotions(
        {stem: [live]}, {stem: src}, {stem}, False, logged.append)

    assert removed == 0
    assert src.exists()
    assert any("could not remove promoted archive copy" in line
               for line in logged)


def test_run_incremental_sheet_set_bump_supersedes_every_sheet(tmp_path, make_pdf):
    # H3: a revision bump that arrives as a whole sheet set must pair each new
    # sheet with the SAME sheet in the tree. Pairing every new sheet against one
    # organized copy archived one sheet and left the others as "no organized
    # copy", which parked them in _orphans/.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    sheets = [("1", "F10126107", "Child one"), ("2", "F10126108", "Child two")]
    for sheet, child, child_name in sheets:
        make_pdf(in_dir / f"F10126106_A___DWG{sheet}.pdf",
                 ["FERMI PART LIST", f"{child} CHILD PART", "NAME",
                  f"Sheet {child_name}"])
        make_pdf(in_dir / f"{child}.pdf", ["NAME", child_name])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    assert sorted(p.name for p in out.rglob("F10126106_A_*.pdf")) == [
        "F10126106_A___DWG1.pdf", "F10126106_A___DWG2.pdf"]

    for sheet, child, child_name in sheets:
        make_pdf(in_dir / f"F10126106_B___DWG{sheet}.pdf",
                 ["FERMI PART LIST", f"{child} CHILD PART", "NAME",
                  f"Sheet {child_name}"])
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    live = {p.name for p in out.rglob("F10126106_*.pdf")
            if p.parent.name != "_superseded"}
    assert live == {"F10126106_B___DWG1.pdf", "F10126106_B___DWG2.pdf"}
    archived = {p.name for p in (out / "_superseded").glob("F10126106_*.pdf")}
    assert archived == {"F10126106_A___DWG1.pdf", "F10126106_A___DWG2.pdf"}
    assert "2 organized revision(s) superseded in place" in text
    assert "no organized copy of F10126106" not in text


def test_run_incremental_supersede_targets_the_same_sheet(tmp_path, make_pdf):
    # H3/M5: one sheet's revision bump archives only that sheet. The sibling
    # sheet is a different drawing, not an old revision of this one, and its
    # folder (with its child subtree) must not be touched.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126105_A.pdf", ["NAME", "Other root"])
    make_pdf(in_dir / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    sheet_two = out / "F10126106 Sheet two"
    assert (sheet_two / "F10126106_A___DWG2.pdf").is_file()
    assert (sheet_two / "F10126108 Child two" / "F10126108.pdf").is_file()

    make_pdf(in_dir / "F10126106_B___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    assert (out / "F10126106 Sheet one" / "F10126106_A___DWG1.pdf").is_file()
    assert (sheet_two / "F10126106_B___DWG2.pdf").is_file()
    assert not (sheet_two / "F10126106_A___DWG2.pdf").exists()
    assert (sheet_two / "F10126108 Child two" / "F10126108.pdf").is_file()
    assert sorted(p.name for p in (out / "_superseded").glob("*.pdf")) == \
        ["F10126106_A___DWG2.pdf"]
    assert "folder name not normalized" not in text


def test_run_incremental_chk_is_archived_against_a_sheeted_live_base(
        tmp_path, make_pdf):
    # A CHK for a base whose live copy is a sheet set (no plain stem) still
    # ranks below the approved sheets: it is archived, never left live, and
    # never reported as a drawing to fetch.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126106__CHK.pdf", ["NAME", "Unapproved twin"])
    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    assert (out / "_superseded" / "F10126106__CHK.pdf").is_file()
    assert not [p for p in out.rglob("F10126106__CHK.pdf")
                if p.parent.name != "_superseded"]
    assert "UNAPPROVED CHK" in text
    assert ctx["chk"] == []


def test_run_incremental_new_sheet_lands_beside_its_siblings(tmp_path, make_pdf):
    # A sheet the tree does not hold is a new drawing, not a revision of the
    # sibling that shares its base: nothing is archived, and both existing
    # sheets keep their folder and child subtree.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126106_B___DWG3.pdf",
             ["FERMI PART LIST", "F10126109 CHILD PART", "NAME", "Sheet three"])
    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Child three"])
    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    live = {p.name: p for p in out.rglob("F10126106_*.pdf")
            if p.parent.name != "_superseded"}
    assert set(live) == {"F10126106_A___DWG1.pdf", "F10126106_A___DWG2.pdf",
                         "F10126106_B___DWG3.pdf"}
    assert live["F10126106_B___DWG3.pdf"].parent.name == "F10126106 Sheet three"
    assert (live["F10126106_B___DWG3.pdf"].parent / "F10126109 Child three"
            / "F10126109.pdf").is_file()
    assert not (out / "_superseded").exists() or \
        not list((out / "_superseded").glob("F10126106_*.pdf"))
    assert "supersedes organized" not in text
    assert ctx["placement_refused"] is False


def test_run_incremental_sheet_set_over_one_untokened_copy(tmp_path, make_pdf):
    # One untokened tree copy can stand in for the first sheet of a set, but
    # only for one: re-offering the consumed stem made the second swap hit an
    # empty stem ("placing as a new PDF") instead of landing beside the first.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106_A.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Plain sheet"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child one"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    assert (out / "F10126106 Plain sheet" / "F10126106_A.pdf").is_file()

    make_pdf(in_dir / "F10126106_B___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Plain sheet"])
    make_pdf(in_dir / "F10126106_B___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Second sheet"])
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Child two"])
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    live = {p.name for p in out.rglob("F10126106_*.pdf")
            if p.parent.name != "_superseded"}
    assert live == {"F10126106_B___DWG1.pdf", "F10126106_B___DWG2.pdf"}
    assert (out / "_superseded" / "F10126106_A.pdf").is_file()
    assert text.count("supersedes organized F10126106_A") == 1
    assert "no organized copy" not in text


def test_run_incremental_lists_a_failed_copy_under_unplaced(
        tmp_path, make_pdf, monkeypatch):
    # A copy a guard refused under a root that DID place leaves no trace in
    # graph reachability, so incremental must pass place_files' failed set or
    # the stem appears under neither Roots nor Unplaced.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    _write_parent(make_pdf, in_dir)
    _write_child(make_pdf, in_dir)
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126109.pdf", [
        "FERMI PART LIST", "F10126110 MIDDLE PART", "F10126111 LOST PART",
        "NAME", "New assembly"])
    make_pdf(in_dir / "F10126110.pdf", ["NAME", "Middle part"])
    make_pdf(in_dir / "F10126111.pdf", ["NAME", "Lost part"])
    real = fsops._copy_atomic

    def flaky(src, dst, root):
        if Path(dst).name == "F10126111.pdf":
            raise OSError("disk full")
        return real(src, dst, root)

    monkeypatch.setattr(fsops, "_copy_atomic", flaky)
    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    assert ctx["placement_refused"] is False
    assert "--- Unplaced PDFs" in text
    unplaced = text.split("--- Unplaced PDFs", 1)[1]
    assert "F10126111" in unplaced
    assert "F10126110" not in unplaced


def test_org_cache_fingerprint_tracks_every_input(monkeypatch):
    # A constant fingerprint (or one missing a field) replays stale records
    # after a release, a PyMuPDF bump, or a Tesseract install.
    from fermi_organizer.extraction import OCR

    base = runmodes._org_cache_fingerprint()
    variants = [
        ("ORG_CACHE_VERSION", runmodes.ORG_CACHE_VERSION + 1),
        ("PDF_ENGINE_VERSION", "0.0.0-test"),
        ("_EXTRACTION_DIGEST", "0000000000000000"),
    ]
    for name, value in variants:
        monkeypatch.setattr(runmodes, name, value)
        assert runmodes._org_cache_fingerprint() != base, name
        monkeypatch.undo()
    monkeypatch.setattr(OCR, "available", not OCR.available)
    assert runmodes._org_cache_fingerprint() != base, "OCR.available"
    monkeypatch.undo()
    monkeypatch.setattr(OCR, "version", "9.9.9-test")
    assert runmodes._org_cache_fingerprint() != base, "OCR.version"


def test_extraction_digest_covers_extraction_and_config():
    # config.py holds the regexes and tolerances that shape a record, so a
    # digest over extraction.py alone would replay stale decisions.
    import hashlib

    pkg = Path(runmodes.__file__).parent
    digest = hashlib.sha256()
    for name in ("extraction.py", "config.py"):
        digest.update(name.encode("utf-8"))
        digest.update((pkg / name).read_bytes())

    assert runmodes._extraction_digest() == digest.hexdigest()[:16]


def test_run_incremental_shared_child_survives_a_two_sheet_bump(tmp_path, make_pdf):
    # Two sheets of one revision bump both list the same child, whose only
    # copy sits under a third parent. The first claim moves it under that
    # sheet (the documented supersede rule); the second must see the moved
    # folder and COPY for its own sheet, not refuse with "could not list
    # folder" against a path that no longer exists.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126105.pdf",
             ["FERMI PART LIST", "F10126111 CHILD PART", "NAME", "Holder"])
    make_pdf(in_dir / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    for stem, name in (("F10126107", "Child one"), ("F10126108", "Child two"),
                       ("F10126111", "Shared child")):
        make_pdf(in_dir / f"{stem}.pdf", ["NAME", name])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    make_pdf(in_dir / "F10126106_B___DWG1.pdf",
             ["FERMI PART LIST", "F10126111 CHILD PART", "NAME", "Sheet one"])
    make_pdf(in_dir / "F10126106_B___DWG2.pdf",
             ["FERMI PART LIST", "F10126111 CHILD PART", "NAME", "Sheet two"])
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    holders = sorted(p.parent.parent.name for p in out.rglob("F10126111.pdf"))
    assert holders == ["F10126106 Sheet one", "F10126106 Sheet two"], holders
    assert "could not list folder" not in text


def test_run_incremental_does_not_report_a_copied_stem_as_unplaced(tmp_path, make_pdf):
    # A shared child refused under one claimant and copied under another is in
    # the tree, so it is not unplaced. The failure set is shared across the
    # per-claimant place_files calls, so the copy must clear it.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    for stem, name in (("F10190001", "Parent A"), ("F10190002", "Parent B")):
        make_pdf(in_dir / f"{stem}.pdf",
                 ["FERMI PART LIST", "F10190003 CHILD PART", "NAME", name])
    make_pdf(in_dir / "F10190003.pdf", ["NAME", "Shared child"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    # A stray file where the child folder belongs under Parent A: that mkdir
    # fails, while the copy under Parent B still lands.
    for parent in ("F10190001 Parent A", "F10190002 Parent B"):
        folder = out / parent / "F10190003 Shared child"
        (folder / "F10190003.pdf").unlink()
        folder.rmdir()
    (out / "F10190001 Parent A" / "F10190003 Shared child").write_text(
        "not a folder", encoding="utf-8")

    logged = []
    ctx = run_incremental(in_dir, out, False, logged.append, jobs=1)
    text = "\n".join(logged)

    assert (out / "F10190002 Parent B" / "F10190003 Shared child"
            / "F10190003.pdf").is_file()
    assert "--- Unplaced PDFs" not in text, text
    assert ctx["placement_refused"] is False


def test_organized_cache_rejects_a_malformed_ocr_record(tmp_path, make_pdf):
    # A corrupted sidecar must force re-extraction, not raise out of the run:
    # `dict(rec["ocr"], secs=0.0)` on a non-mapping is an uncaught TypeError.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126106.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Parent"])
    make_pdf(in_dir / "F10126107.pdf", ["NAME", "Child"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    make_pdf(in_dir / "F10126108.pdf", ["NAME", "Trigger"])
    run_incremental(in_dir, out, False, lambda m: None, jobs=1)

    cache = out / runmodes.ORG_CACHE_NAME
    data = json.loads(cache.read_text(encoding="utf-8"))
    for rec in data["stems"].values():
        rec["ocr"] = "not a mapping"
    cache.write_text(json.dumps(data), encoding="utf-8")

    make_pdf(in_dir / "F10126109.pdf", ["NAME", "Trigger two"])
    logged = []
    run_incremental(in_dir, out, False, logged.append, jobs=1)
    assert any("re-extracting" in line for line in logged), logged


def test_org_cache_key_sees_a_same_stat_replacement(tmp_path):
    # A restore that puts the old size and mtime back is invisible to
    # (size, mtime). The key also carries ctime, which no user-space tool sets
    # back (POSIX inode change time, Windows creation time of the replaced
    # file), so the stale record cannot win.
    import os as _os
    import time as _time

    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF-1.4 old")
    before = runmodes._org_cache_key(pdf)
    st = _os.stat(pdf)
    # Windows creation times advance with the system clock tick (~15.6 ms):
    # two files written back to back can share one, so wait for the next.
    _time.sleep(0.06)
    staging = tmp_path / "replacement.pdf"
    staging.write_bytes(b"%PDF-1.4 new")
    _os.utime(staging, ns=(st.st_atime_ns, st.st_mtime_ns))
    _os.replace(staging, pdf)
    after = runmodes._org_cache_key(pdf)

    # Size and mtime alone cannot tell these files apart...
    assert after[:2] == before[:2]
    # ...and ctime does, so the record is a miss and the copy is re-extracted.
    assert after != before


def test_incremental_dry_run_second_superseder_copies_the_child(tmp_path,
                                                                make_pdf):
    # Two superseding revisions list one child the tree holds once, under a
    # third parent. Nothing moves in a dry run, so the second claimant must
    # still see the child where it is and log the copy it will make.
    # Remapping the index to the plan's path made it read as unlistable and
    # silently dropped the copy.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126105.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent P"])
    # Two roots, so each has an organized folder for its revision to replace.
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126160 OTHER PART", "NAME", "Parent A"])
    make_pdf(in_dir / "F10126107.pdf", [
        "FERMI PART LIST", "F10126160 OTHER PART", "NAME", "Parent B"])
    make_pdf(in_dir / "F10126150.pdf", ["NAME", "Shared part"])
    make_pdf(in_dir / "F10126160.pdf", ["NAME", "Other part"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)
    assert (out / "F10126105 Parent P" / "F10126150 Shared part"
            / "F10126150.pdf").is_file()

    make_pdf(in_dir / "F10126106_B.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent A rev B"])
    make_pdf(in_dir / "F10126107_B.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent B rev B"])

    logged = []
    run_incremental(in_dir, out, True, logged.append, jobs=1)
    text = "\n".join(logged)

    assert "supersedes organized F10126106" in text, text
    assert "could not list folder" not in text, text
    assert any(line.startswith("  [DRY-RUN] copy")
               and "F10126150 Shared part" in line
               for line in logged), text


def test_supersede_move_refuses_a_folder_holding_a_sibling_sheet(tmp_path,
                                                                 make_pdf):
    # A hand-made tree can hold two sheets of one base in one folder. ___DWG2
    # is a distinct live drawing, and the plan gives each sheet its own
    # folder: carrying it under this parent would move it off-plan.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out = tmp_path / "out"
    make_pdf(in_dir / "F10126105.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent P"])
    make_pdf(in_dir / "F10126106.pdf", [
        "FERMI PART LIST", "F10126160 OTHER PART", "NAME", "Parent A"])
    make_pdf(in_dir / "F10126150.pdf", ["NAME", "Shared part"])
    make_pdf(in_dir / "F10126160.pdf", ["NAME", "Other part"])
    run_full(in_dir, out, False, lambda m: None, jobs=1)

    child_folder = out / "F10126105 Parent P" / "F10126150 Shared part"
    make_pdf(child_folder / "F10126150___DWG2.pdf", ["NAME", "Shared part"])

    make_pdf(in_dir / "F10126106_B.pdf", [
        "FERMI PART LIST", "F10126150 SHARED PART", "NAME", "Parent A rev B"])
    logged = []
    run_incremental(in_dir, out, True, logged.append, jobs=1)
    text = "\n".join(logged)

    assert "supersedes organized F10126106" in text, text
    assert "folder shared with F10126150___DWG2.pdf" in text, text
    assert not any(line.startswith("  [DRY-RUN] move")
                   and "F10126150 Shared part" in line
                   for line in logged), text
