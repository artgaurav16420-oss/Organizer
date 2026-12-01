"""Repair mode: reconciling an existing tree with the plan its own PDFs imply.

Covers the fsops reconcile pass (move, prune, refuse) and the run_repair mode
(no-op on a clean tree, wrongly parked orphans, wrongly archived revisions,
damaged trees converging on a full-run plan).
"""
import shutil
from pathlib import Path

import os

import pytest

from fermi_organizer.fsops import _folder_removable, reconcile_tree, remove_empty_dirs
from fermi_organizer.runmodes import run_full, run_incremental, run_repair
from tests.test_mode_parity import _live_paths


def _clean_tree(tmp_path, make_pdf):
    """A two-drawing tree: parent's parts list names the child."""
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Child part"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)
    return src, out


# --- fsops.reconcile_tree -------------------------------------------------

def test_remove_empty_dirs_keeps_system_and_root(tmp_path):
    root = tmp_path / "out"
    (root / "A" / "B").mkdir(parents=True)
    (root / "A" / "C").mkdir()
    (root / "_orphans" / "X").mkdir(parents=True)
    (root / "A" / "keep.pdf").write_bytes(b"%PDF-1.4\n")
    assert remove_empty_dirs(root, False, lambda m: None) == 2
    assert not (root / "A" / "B").exists()
    assert not (root / "A" / "C").exists()
    assert (root / "_orphans" / "X").exists()
    assert root.is_dir()


def test_folder_removable_only_with_identical_copies(tmp_path):
    root = tmp_path / "out"
    dup, good = root / "OLD", root / "A" / "NEW"
    dup.mkdir(parents=True)
    good.mkdir(parents=True)
    (dup / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    (good / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    planned = {"F10197062": [("A", "NEW")]}
    assert _folder_removable(dup, planned, root) == (True, "")

    (good / "F10197062.pdf").write_bytes(b"%PDF-1.4\nDIFFERENT")
    ok, reason = _folder_removable(dup, planned, root)
    assert not ok
    assert "no identical copy" in reason

    (good / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    (dup / "notes.txt").write_text("keep me")
    ok, reason = _folder_removable(dup, planned, root)
    assert not ok
    assert "non-PDF" in reason


def test_folder_removable_does_not_vouch_for_its_own_copy(tmp_path):
    # A drawing already at its planned path must not count as its own twin:
    # the stale folder then holds a correctly placed child, and removing it
    # would delete that drawing's only copy.
    root = tmp_path / "out"
    stale_child = root / "STALE" / "F10197063"
    stale_child.mkdir(parents=True)
    (stale_child / "F10197063.pdf").write_bytes(b"%PDF-1.4\nonly copy")
    (root / "STALE" / "F10197062.pdf").write_bytes(b"%PDF-1.4\nstale")
    (root / "KEEP").mkdir()
    (root / "KEEP" / "F10197062.pdf").write_bytes(b"%PDF-1.4\nstale")
    organized = {"F10197062": [root / "STALE" / "F10197062.pdf",
                               root / "KEEP" / "F10197062.pdf"],
                 "F10197063": [stale_child / "F10197063.pdf"]}
    planned = {"F10197062": [("KEEP",)],
               "F10197063": [("STALE", "F10197063")]}

    counts, review = reconcile_tree(organized, planned, root, False,
                                    lambda m: None, {})

    assert counts["removed"] == 0
    assert (stale_child / "F10197063.pdf").exists()
    assert any("already at its planned path" in line for line in review)


def test_folder_removable_refuses_a_symlinked_planned_target(tmp_path):
    # A planned target that is a symlink to an outside file is not an
    # independent in-tree copy, so it cannot justify deleting the duplicate.
    root = tmp_path / "out"
    dup, good = root / "OLD", root / "A" / "NEW"
    dup.mkdir(parents=True)
    good.mkdir(parents=True)
    (dup / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4\nsame")
    try:
        (good / "F10197062.pdf").symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation not permitted")

    ok, reason = _folder_removable(dup, {"F10197062": [("A", "NEW")]}, root)

    assert not ok
    assert "no identical copy" in reason


def test_folder_removable_keeps_a_symlink_entry(tmp_path):
    # A symlink is a manual entry even when it is broken; is_file() alone
    # would skip it and the folder would be removed around it.
    root = tmp_path / "out"
    dup, good = root / "OLD", root / "A" / "NEW"
    dup.mkdir(parents=True)
    good.mkdir(parents=True)
    (dup / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    (good / "F10197062.pdf").write_bytes(b"%PDF-1.4\nsame")
    try:
        (dup / "manual-link").symlink_to(dup / "does-not-exist")
    except OSError:
        pytest.skip("symlink creation not permitted")
    ok, reason = _folder_removable(dup, {"F10197062": [("A", "NEW")]}, root)
    assert not ok
    assert "non-PDF" in reason


def test_reconcile_moves_a_misplaced_folder(tmp_path):
    root = tmp_path / "out"
    (root / "A" / "F10126106").mkdir(parents=True)
    (root / "A" / "F10126106" / "F10126106.pdf").write_bytes(b"%PDF-1.4\nchild")
    (root / "WRONG" / "F10126107").mkdir(parents=True)
    (root / "WRONG" / "F10126107" / "F10126107.pdf").write_bytes(b"%PDF-1.4\nchild2")
    organized = {"F10126106": [root / "A" / "F10126106" / "F10126106.pdf"],
                 "F10126107": [root / "WRONG" / "F10126107" / "F10126107.pdf"]}
    planned = {"F10126106": [("A", "F10126106")],
               "F10126107": [("A", "F10126107")]}
    moved_dirs = {}
    logs = []

    counts, review = reconcile_tree(organized, planned, root, False,
                                    logs.append, moved_dirs)
    assert counts["moved"] == 1
    assert review == []
    assert (root / "A" / "F10126107" / "F10126107.pdf").exists()
    assert not (root / "WRONG" / "F10126107").exists()
    # The emptied parent is swept by the mode's post-reconcile pass.
    assert remove_empty_dirs(root, False, lambda m: None) == 1
    assert not (root / "WRONG").exists()
    # A second pass has nothing left to do.
    counts2, review2 = reconcile_tree(organized, planned, root, False,
                                      logs.append, moved_dirs)
    assert counts2 == {"moved": 0, "copied": 0, "removed": 0, "review": 0}
    assert review2 == []


def test_reconcile_removes_a_verified_duplicate_only(tmp_path):
    root = tmp_path / "out"
    for name in ("KEEP", "DUP"):
        d = root / name / "F10197062"
        d.mkdir(parents=True)
        (d / "F10197062.pdf").write_bytes(b"%PDF-1.4\nduplicate bytes")
    organized = {"F10197062": [root / "KEEP" / "F10197062" / "F10197062.pdf",
                               root / "DUP" / "F10197062" / "F10197062.pdf"]}
    planned = {"F10197062": [("KEEP", "F10197062")]}
    counts, review = reconcile_tree(organized, planned, root, False,
                                    lambda m: None, {})
    assert counts["removed"] == 1
    assert review == []
    assert not (root / "DUP" / "F10197062").exists()
    assert (root / "KEEP" / "F10197062" / "F10197062.pdf").exists()


def test_reconcile_keeps_a_differing_duplicate_for_review(tmp_path):
    root = tmp_path / "out"
    for name, payload in (("KEEP", b"one"), ("DUP", b"two")):
        d = root / name / "F10197062"
        d.mkdir(parents=True)
        (d / "F10197062.pdf").write_bytes(b"%PDF-1.4\n" + payload)
    organized = {"F10197062": [root / "KEEP" / "F10197062" / "F10197062.pdf",
                               root / "DUP" / "F10197062" / "F10197062.pdf"]}
    planned = {"F10197062": [("KEEP", "F10197062")]}
    counts, review = reconcile_tree(organized, planned, root, False,
                                    lambda m: None, {})
    assert counts["removed"] == 0
    assert len(review) == 1 and "no identical copy" in review[0]
    assert (root / "DUP" / "F10197062" / "F10197062.pdf").exists()


def test_reconcile_rehomes_a_root_and_refuses_a_long_path(tmp_path):
    root = tmp_path / "out"
    (root / "F10197062").mkdir(parents=True)
    (root / "F10197062" / "F10197062.pdf").write_bytes(b"%PDF-1.4\nroot")
    organized = {"F10197062": [root / "F10197062" / "F10197062.pdf"]}
    counts, review = reconcile_tree(organized, {"F10197062": [("A", "F10197062")]},
                                    root, False, lambda m: None, {})
    assert counts["moved"] == 1 and review == []
    assert (root / "A" / "F10197062" / "F10197062.pdf").exists()
    assert not (root / "F10197062").exists()

    # A target whose deepest file path would exceed MAX_PATH is refused, not
    # half-moved.
    (root / "B" / "SHORT").mkdir(parents=True)
    (root / "B" / "SHORT" / "F10197063.pdf").write_bytes(b"%PDF-1.4\nlong")
    organized = {"F10197063": [root / "B" / "SHORT" / "F10197063.pdf"]}
    planned = {"F10197063": [("B", "X" * 100, "Y" * 100, "F10197063")]}
    counts, review = reconcile_tree(organized, planned, root, False,
                                    lambda m: None, {})
    assert counts["moved"] == 0
    # A refused move must reach the review list: otherwise the CLI exits 0
    # with the tree still off plan.
    assert len(review) == 1 and "refused" in review[0]
    assert (root / "B" / "SHORT" / "F10197063.pdf").exists()


# --- run_repair -----------------------------------------------------------

def test_reconcile_refuses_a_move_when_the_source_cannot_be_listed(tmp_path,
                                                                   monkeypatch):
    # longest_dest_path returns None when the subtree cannot be listed; moving
    # anyway would skip the MAX_PATH guard, so the move is refused and
    # reported instead.
    from fermi_organizer import fsops
    root = tmp_path / "out"
    (root / "WRONG" / "F2").mkdir(parents=True)
    (root / "WRONG" / "F2" / "F2.pdf").write_bytes(b"%PDF-1.4\nchild")
    organized = {"F2": [root / "WRONG" / "F2" / "F2.pdf"]}
    monkeypatch.setattr(fsops, "longest_dest_path", lambda target, folder: None)

    counts, review = reconcile_tree(organized, {"F2": [("A", "F2")]}, root,
                                    False, lambda m: None, {})

    assert counts["moved"] == 0
    assert any("refused" in line for line in review)
    assert (root / "WRONG" / "F2" / "F2.pdf").exists()


def test_run_repair_is_a_no_op_on_a_clean_tree(tmp_path, make_pdf):
    _src, out = _clean_tree(tmp_path, make_pdf)
    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)

    assert ctx["repair"]["moved"] == 0
    assert ctx["repair"]["copied"] == 0
    assert ctx["repair"]["removed"] == 0
    assert ctx["repair"]["renamed"] == 0
    assert ctx["repair"]["adopted"] == 0
    assert ctx["repair"]["promoted"] == 0
    assert ctx["repair"]["review"] == []
    assert ctx["repair_required"] is False
    assert not any("WARNING" in line for line in lines)
    # Repair wording, not the incremental "new PDFs arrived" summary.
    assert any("Candidates examined:" in line for line in lines)
    assert not any("New PDFs scanned:" in line for line in lines)
    # The report still describes the whole tree, exactly like a full run.
    assert ctx["roots"] == [("F10126999", [])]


def test_run_repair_dry_run_changes_nothing(tmp_path, make_pdf):
    _src, out = _clean_tree(tmp_path, make_pdf)
    child = next(out.rglob("F10197062.pdf"))
    shutil.move(str(child.parent), str(out / "WRONG PLACE"))
    before = _live_paths(out)

    ctx = run_repair(out, dry_run=True, log=lambda m: None, jobs=1)
    assert ctx["repair"]["moved"] == 1        # planned, not performed
    assert _live_paths(out) == before


def test_repair_adopts_a_wrongly_parked_orphan(tmp_path, make_pdf):
    _src, out = _clean_tree(tmp_path, make_pdf)
    child = next(out.rglob("F10197062.pdf"))
    orphans = out / "_orphans"
    orphans.mkdir(exist_ok=True)
    shutil.move(str(child.parent), str(orphans / child.parent.name))
    in_tree = [p for p in out.rglob("F10197062.pdf")
               if not p.relative_to(out).parts[0].startswith("_")]
    assert not in_tree

    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)
    assert ctx["repair"]["adopted"] == 1
    assert ctx["repair"]["review"] == []
    live = [p for p in out.rglob("F10197062.pdf")
            if not p.relative_to(out).parts[0].startswith("_")]
    assert len(live) == 1
    assert live[0].parent.parent.name.startswith("F10126999")
    # The parked copy is retired once the drawing is back in the tree. The
    # parked folder was moved in, so the check must recurse.
    assert not list(orphans.rglob("*.pdf"))


def test_repair_promotes_an_archived_newer_revision(tmp_path, make_pdf):
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Older revision"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)
    assert [p.name for p in out.rglob("F10197062*.pdf")] == ["F10197062.pdf"]

    # An older run archived a newer revision under the archive's prefixed name.
    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    make_pdf(tmp_path / "staged.pdf", ["NAME", "Newer revision"])
    shutil.copy2(tmp_path / "staged.pdf", sup / "1.1.2.0 F10197062-B.pdf")

    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)
    assert ctx["repair"]["promoted"] == 1
    assert ctx["repair"]["review"] == []
    live = {Path(p).name.lower() for p in _live_paths(out)}
    assert "f10197062_b.pdf" in live          # canonical name, no archive prefix
    assert "f10197062.pdf" not in live
    # The promoted source is gone from the archive; the demoted copy is in it,
    # so nothing was lost.
    assert not (sup / "1.1.2.0 F10197062-B.pdf").exists()
    archived = sorted(p.name for p in sup.glob("*.pdf"))
    assert archived and all("F10197062" in name for name in archived)

    # Idempotent: the swap is stable and the archive is not re-opened.
    again = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert again["repair"]["promoted"] == 0
    assert again["repair"]["review"] == []


def test_repair_keeps_an_archived_chk_out_of_the_tree(tmp_path, make_pdf):
    # An unapproved CHK never displaces an approved drawing, even when its
    # revision letter is higher.
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Approved, no revision"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    make_pdf(tmp_path / "chk.pdf", ["NAME", "Unapproved"])
    shutil.copy2(tmp_path / "chk.pdf", sup / "1.1.2.0 F10197062-B-CHK.pdf")

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["promoted"] == 0
    assert (sup / "1.1.2.0 F10197062-B-CHK.pdf").exists()
    live = {Path(p).name.lower() for p in _live_paths(out)}
    assert "f10197062.pdf" in live


def test_repair_promotes_only_the_top_archived_revision(tmp_path, make_pdf):
    # Two archived revisions of one base: only the highest is promoted, and the
    # loser stays exactly where it is (no second archive entry under a new name).
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Live revision"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    make_pdf(tmp_path / "b.pdf", ["NAME", "Revision B"])
    make_pdf(tmp_path / "c.pdf", ["NAME", "Revision C"])
    shutil.copy2(tmp_path / "b.pdf", sup / "1.1.2.0 F10197062-B.pdf")
    shutil.copy2(tmp_path / "c.pdf", sup / "1.1.3.0 F10197062-C.pdf")
    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["promoted"] == 1
    live = {Path(p).name.lower() for p in _live_paths(out)}
    assert "f10197062_c.pdf" in live
    # The lower archived revision is untouched, the promoted source is gone, and
    # the demoted live copy is archived - with no second entry named after the
    # promoted revision (that would be archive churn).
    assert sorted(p.name for p in sup.glob("*.pdf")) == [
        "1.1.2.0 F10197062-B.pdf", "F10197062.pdf"]


def test_repair_promotes_every_sheet_at_the_top_archived_revision(tmp_path, make_pdf):
    # Two DWG sheets archived at the same revision: promoting one alone would
    # leave the other tied with the new live rank and never reconsidered.
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Live revision"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    for sheet in ("1", "2"):
        make_pdf(tmp_path / f"sheet{sheet}.pdf", ["NAME", f"Sheet {sheet}"])
        shutil.copy2(tmp_path / f"sheet{sheet}.pdf",
                     sup / f"1.1.2.0 F10197062-B_DWG{sheet}.pdf")

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["promoted"] == 2
    live = {Path(p).name.lower() for p in _live_paths(out)}
    assert {"f10197062_b_dwg1.pdf", "f10197062_b_dwg2.pdf"} <= live


def test_repair_promotes_every_sheet_of_an_archived_revision(tmp_path, make_pdf):
    # The live copy is a sheet set and the archive holds the same sheets at a
    # higher revision. Each archived sheet must pair with its own sheet, so both
    # promote in one pass (a per-base pairing swapped one and stranded the other).
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(src / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    make_pdf(src / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(src / "F10126108.pdf", ["NAME", "Child two"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    for sheet in ("1", "2"):
        make_pdf(tmp_path / f"sheet{sheet}.pdf", ["NAME", f"Sheet {sheet}"])
        shutil.copy2(tmp_path / f"sheet{sheet}.pdf",
                     sup / f"1.1.2.0 F10126106-B___DWG{sheet}.pdf")

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)

    assert ctx["repair"]["promoted"] == 2
    live = {Path(p).name.lower() for p in _live_paths(out)
            if Path(p).name.lower().startswith("f10126106")}
    assert live == {"f10126106_b___dwg1.pdf", "f10126106_b___dwg2.pdf"}
    archived = {p.name.lower() for p in sup.glob("*.pdf")}
    assert "1.1.2.0 f10126106-b___dwg1.pdf" not in archived
    assert "1.1.2.0 f10126106-b___dwg2.pdf" not in archived


def test_repair_keeps_a_correctly_archived_watermarked_loser(tmp_path, make_pdf):
    # Same base, same stem group: an archived duplicate of a live stem is a
    # duplicate-resolution matter, not a promotion. It stays archived.
    _src, out = _clean_tree(tmp_path, make_pdf)
    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    make_pdf(tmp_path / "dup.pdf", ["NAME", "Child part"])
    shutil.copy2(tmp_path / "dup.pdf", sup / "1.1.2.0 F10197062.pdf")

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["promoted"] == 0
    assert (sup / "1.1.2.0 F10197062.pdf").exists()


def test_repair_converges_a_damaged_tree_on_the_full_run_plan(tmp_path, make_pdf):
    src, out = _clean_tree(tmp_path, make_pdf)
    reference = tmp_path / "reference"
    run_full(src, reference, False, lambda m: None, jobs=1)

    # Damage: the child leaves its parent's folder, and the parent's folder
    # carries a stale name.
    child = next(out.rglob("F10197062.pdf"))
    shutil.move(str(child.parent), str(out / "LOOSE CHILD"))
    parent_folder = next(p for p in out.iterdir() if p.name.startswith("F10126999"))
    parent_folder.rename(out / "F10126999 STALE NAME")
    assert _live_paths(out) != _live_paths(reference)

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["review"] == []
    assert _live_paths(out) == _live_paths(reference)

    # Nothing left to reconcile, and the report agrees with a full run.
    again = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert again["repair"]["moved"] == 0
    assert again["repair"]["removed"] == 0
    assert again["repair"]["renamed"] == 0
    assert again["repair"]["review"] == []


def test_repair_reports_a_rename(tmp_path, make_pdf):
    _src, out = _clean_tree(tmp_path, make_pdf)
    # An earlier run named the child's folder with the wrong (bare) name.
    child = next(out.rglob("F10197062.pdf"))
    child.parent.rename(child.parent.parent / "F10197062")
    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)
    assert ctx["repair"]["renamed"] == 1
    assert any("--- Repair (tree reconciliation) ---" in line for line in lines)
    assert any("Folders renamed:        1" in line for line in lines)


def test_repair_needs_an_organized_tree(tmp_path, make_pdf):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(Exception) as exc:
        run_repair(empty, dry_run=False, log=lambda m: None, jobs=1)
    assert "No organized PDFs" in str(exc.value)


def test_repair_is_available_from_incremental_trees(tmp_path, make_pdf):
    # A tree built by an incremental run repairs just as cleanly as a full one.
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Parent part"])
    out = tmp_path / "out"
    run_incremental(src, out, False, lambda m: None, jobs=1)
    make_pdf(src / "F10197062.pdf", ["NAME", "Child part"])
    run_incremental(src, out, False, lambda m: None, jobs=1)

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert ctx["repair"]["review"] == []
    assert ctx["repair"]["moved"] == 0


def test_sweep_stale_repair_staging_only_removes_old_prefixed_dirs(tmp_path, monkeypatch):
    # A repair killed by SIGKILL leaves its staged drawing copies in %TEMP%:
    # _REPAIR_STAGING is in memory, so the in-process sweep cannot see them.
    # The stateless pass removes our prefix, but only when the directory is
    # older than the age gate, so a live concurrent repair keeps its own.
    import os
    import time

    from fermi_organizer import runmodes as rm

    monkeypatch.setattr(rm.tempfile, "gettempdir", lambda: str(tmp_path))
    stale = tmp_path / "fermi_repair_stale"
    fresh = tmp_path / "fermi_repair_fresh"
    other = tmp_path / "not_ours"
    for path in (stale, fresh, other):
        path.mkdir()
    old = time.time() - 48 * 3600
    os.utime(stale, (old, old))

    logged = []
    rm.sweep_stale_repair_staging(logged.append)

    assert not stale.exists()
    assert fresh.exists() and other.exists()
    assert any("abandoned repair staging" in line for line in logged)


def test_reconcile_copies_into_a_second_planned_folder(tmp_path, make_pdf):
    # A stem claimed by two planned parents and present in only one folder: the
    # reconcile pass must copy it into the second, not report success without
    # the copy (this path had 1/21 statements covered).
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    (out / "A").mkdir(parents=True)
    make_pdf(out / "A" / "F10126106.pdf", ["NAME", "WIDGET"])
    organized = {"F10126106": [out / "A" / "F10126106.pdf"]}
    planned = {"F10126106": [("A",), ("B",)]}
    logged = []

    counts, review = reconcile_tree(organized, planned, out, False,
                                    logged.append, FolderMoves())

    assert (out / "B" / "F10126106.pdf").is_file()
    assert counts["copied"] == 1
    assert counts["review"] == 0
    assert review == []
    assert sorted(p.relative_to(out).parts[0] for p in organized["F10126106"]) == [
        "A", "B"]


def _shared_child_tree(root):
    """PARENT holding a root copy, an on-plan copy, and two sibling shared copies.

    Both F10126004 copies live inside PARENT, each planned under its own
    sibling folder there, so each one's only planned twin is the other.
    """
    x = root / "PARENT" / "Xdir"
    y = root / "PARENT" / "Ydir"
    x.mkdir(parents=True)
    y.mkdir(parents=True)
    (root / "PARENT" / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    (x / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    (x / "SHARED").mkdir()
    (y / "SHARED").mkdir()
    (x / "SHARED" / "F10126004.pdf").write_bytes(b"%PDF-1.4\nshared")
    (y / "SHARED" / "F10126004.pdf").write_bytes(b"%PDF-1.4\nshared")
    (root / "G_ROOT" / "Xdir").mkdir(parents=True)
    (root / "G_ROOT" / "Xdir" / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    return x, y


def test_folder_removable_does_not_accept_a_twin_inside_the_folder(tmp_path):
    # The delete rule's proof must be existential over copies that OUTLIVE the
    # rmtree. Two copies of one stem planned under two sibling folders inside
    # the doomed folder would otherwise vouch for each other and both die.
    root = tmp_path / "out"
    for side in ("Xdir", "Ydir"):
        (root / "PARENT" / side / "SHARED").mkdir(parents=True)
        (root / "PARENT" / side / "SHARED" / "F10126004.pdf").write_bytes(
            b"%PDF-1.4\nshared")
    planned = {"F10126004": [("PARENT", "Xdir", "SHARED"),
                             ("PARENT", "Ydir", "SHARED")]}

    ok, reason = _folder_removable(root / "PARENT", planned, root)

    assert not ok
    # Either refusal reason is a fix (a copy at its own planned path is caught
    # first when rglob reaches one of them); the old code answered True here.
    assert "F10126004.pdf" in reason


def test_reconcile_keeps_every_copy_of_a_stem_whose_twins_are_inside_the_pruned_folder(
        tmp_path):
    # Driving the real destructive path: PARENT is an off-plan folder, and its
    # two shared copies of F10126004 vouched for each other, so reconcile_tree
    # rmtree'd PARENT and erased both (and only) copies with exit 0. The plan's
    # third claim must then be filled from a surviving copy.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    root = tmp_path / "out"
    x, y = _shared_child_tree(root)
    organized = {"F10126002": [root / "PARENT" / "F10126002.pdf",
                               x / "F10126002.pdf",
                               root / "G_ROOT" / "Xdir" / "F10126002.pdf"],
                 "F10126004": [x / "SHARED" / "F10126004.pdf",
                               y / "SHARED" / "F10126004.pdf"]}
    planned = {"F10126002": [("PARENT", "Xdir"), ("G_ROOT", "Xdir")],
               "F10126004": [("PARENT", "Xdir", "SHARED"),
                             ("PARENT", "Ydir", "SHARED"),
                             ("G_ROOT", "Xdir", "SHARED")]}
    logged = []

    counts, review = reconcile_tree(organized, planned, root, False,
                                    logged.append, FolderMoves())

    assert counts["removed"] == 0
    assert (x / "SHARED" / "F10126004.pdf").is_file()
    assert (y / "SHARED" / "F10126004.pdf").is_file()
    assert review, "an unreconciled tree must reach the review list (exit 2)"
    # The plan's third claim is filled from a surviving copy.
    assert (root / "G_ROOT" / "Xdir" / "SHARED" / "F10126004.pdf").is_file()
    assert counts["copied"] == 1


def test_reconcile_keeps_a_folder_holding_a_copy_already_at_its_planned_path(
        tmp_path):
    # PARENT/Xdir/F10126002.pdf sits exactly where the plan wants it, but PARENT
    # was pruned on the word of the copy at G_ROOT/Xdir, and `missing` was built
    # before the prune so nothing re-placed it: the tree ended off plan, silently.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    root = tmp_path / "out"
    x = root / "PARENT" / "Xdir"
    x.mkdir(parents=True)
    (root / "PARENT" / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    (x / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    (root / "G_ROOT" / "Xdir").mkdir(parents=True)
    (root / "G_ROOT" / "Xdir" / "F10126002.pdf").write_bytes(b"%PDF-1.4\nroot")
    organized = {"F10126002": [root / "PARENT" / "F10126002.pdf",
                               x / "F10126002.pdf",
                               root / "G_ROOT" / "Xdir" / "F10126002.pdf"]}
    planned = {"F10126002": [("PARENT", "Xdir"), ("G_ROOT", "Xdir")]}

    counts, review = reconcile_tree(organized, planned, root, False,
                                    lambda m: None, FolderMoves())

    assert counts["removed"] == 0
    assert counts["moved"] == 0
    assert (x / "F10126002.pdf").is_file(), "the on-plan copy was pruned"
    assert any("PARENT" in line for line in review)


def test_reconcile_fills_an_existing_planned_folder(tmp_path, make_pdf):
    # A planned second folder can already exist (left by an earlier refused
    # copy, or made by hand). _place_copy skipped it silently, so the stem
    # stayed off plan with no report and repair exited 0.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    (out / "A").mkdir(parents=True)
    make_pdf(out / "A" / "F10126106.pdf", ["NAME", "WIDGET"])
    (out / "B").mkdir()
    organized = {"F10126106": [out / "A" / "F10126106.pdf"]}
    planned = {"F10126106": [("A",), ("B",)]}
    logged = []

    reconcile_tree(organized, planned, out, True, logged.append, FolderMoves())

    assert any("[DRY-RUN] mkdir+copy F10126106.pdf -> B" in m
               for m in logged)
    assert not (out / "B" / "F10126106.pdf").exists()

    counts, review = reconcile_tree(organized, planned, out, False,
                                    logged.append, FolderMoves())

    assert (out / "B" / "F10126106.pdf").read_bytes() == \
        (out / "A" / "F10126106.pdf").read_bytes()
    assert counts["copied"] == 1
    assert review == []


def test_reconcile_warns_when_a_planned_folder_is_a_file(tmp_path, make_pdf):
    # A plain file where the planned folder belongs is a real refusal: it must
    # warn (and reach the review list) instead of returning silently.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    (out / "A").mkdir(parents=True)
    make_pdf(out / "A" / "F10126106.pdf", ["NAME", "WIDGET"])
    (out / "B").write_text("occupied")
    organized = {"F10126106": [out / "A" / "F10126106.pdf"]}
    planned = {"F10126106": [("A",), ("B",)]}
    logged = []

    counts, review = reconcile_tree(organized, planned, out, False,
                                    logged.append, FolderMoves())

    assert counts["copied"] == 0
    assert (out / "B").read_text() == "occupied"
    assert any("planned folder is a file" in m for m in logged)
    assert counts["review"] == 1
    assert "copy to B refused" in review[0]


def test_reconcile_reports_a_refused_second_copy(tmp_path, make_pdf):
    # The copy branch only counted the success case, so a refused copy left
    # the stem off plan while the repair reported "Needs manual review: 0" and
    # the CLI exited 0. It must reach the review list like a refused move.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    (out / "A").mkdir(parents=True)
    make_pdf(out / "A" / "F10126106.pdf", ["NAME", "WIDGET"])
    (out / "B").write_bytes(b"occupied")
    organized = {"F10126106": [out / "A" / "F10126106.pdf"]}
    planned = {"F10126106": [("A",), ("B",)]}

    counts, review = reconcile_tree(organized, planned, out, False,
                                    lambda m: None, FolderMoves())

    assert counts["copied"] == 0
    assert counts["review"] == 1
    assert "copy to B refused" in review[0]
    assert "no copy at the planned path" in review[0]
    assert (out / "B").read_bytes() == b"occupied"
    assert not (out / "B" / "F10126106.pdf").exists()
    assert (out / "A" / "F10126106.pdf").is_file()


def test_repair_reports_an_off_plan_second_claimant_copy(tmp_path, make_pdf):
    # End to end: a shared child is planned under both parents; one planned
    # folder is blocked by a plain file, so repair cannot place that copy and
    # must report it (exit 2) instead of exiting 0 over an off-plan tree.
    from fermi_organizer.cli import _refusal_exit_code

    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10127001.pdf",
             ["FERMI PART LIST", "F10126106 CHILD PART", "NAME", "Parent one"])
    make_pdf(src / "F10127002.pdf",
             ["FERMI PART LIST", "F10126106 CHILD PART", "NAME", "Parent two"])
    make_pdf(src / "F10126106.pdf", ["NAME", "Child widget"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)
    by_parent = {p.parent.parent.name.split()[0]: p
                 for p in out.rglob("F10126106.pdf")}
    assert sorted(by_parent) == ["F10127001", "F10127002"], sorted(by_parent)

    # Break the second planned folder: a plain file where the folder belongs.
    broken = by_parent["F10127002"].parent
    keep = by_parent["F10127001"]
    shutil.rmtree(str(broken))
    broken.write_bytes(b"occupied")

    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)
    assert ctx["repair"]["copied"] == 0
    assert ctx["repair_required"] is True
    assert len(ctx["repair"]["review"]) == 1
    line = ctx["repair"]["review"][0]
    assert "F10126106" in line and "copy to " in line and "refused" in line
    assert _refusal_exit_code(ctx) == 2
    assert keep.is_file()
    assert broken.read_bytes() == b"occupied"
    assert not broken.is_dir()

    # The plan really did require the second copy: with the blocker gone the
    # next repair places it and the tree is clean again.
    broken.unlink()
    again = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert again["repair"]["copied"] == 1
    assert again["repair"]["review"] == []
    assert again["repair_required"] is False
    assert _refusal_exit_code(again) == 0
    assert len(list(out.rglob("F10126106.pdf"))) == 2


def test_reconcile_refuses_a_folder_shared_with_another_drawing(tmp_path):
    # _move_folder relocated the folder that holds a stem's PDF wholesale, so
    # one drawing misfiled into another root's folder carried that whole root
    # (its own PDF and child subtree) under the wrong parent, exit 0.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    shared = out / "F10126999 Parent part"
    shared.mkdir(parents=True)
    (shared / "F10126999.pdf").write_bytes(b"%PDF-1.4\nparent")
    (shared / "F10197062.pdf").write_bytes(b"%PDF-1.4\nmisfiled child")
    organized = {"F10197062": [shared / "F10197062.pdf"]}
    planned = {"F10197062": [("F10126000 Other root", "F10197062 Child part")]}
    logged = []

    counts, review = reconcile_tree(organized, planned, out, False,
                                    logged.append, FolderMoves())

    assert counts["moved"] == 0
    assert (shared / "F10126999.pdf").is_file(), "the other drawing was carried"
    assert (shared / "F10197062.pdf").is_file()
    assert not (out / "F10126000 Other root").exists()
    assert len(review) == 1 and "refused" in review[0]
    assert any("folder shared with F10126999.pdf" in m for m in logged)


def test_reconcile_moves_a_sheet_set_folder_together(tmp_path):
    # Guard rail for the shared-folder rule: sheet siblings of one part share a
    # folder by plan, so they are one drawing and the folder still moves.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    wrong = out / "WRONG" / "F10126106 Part"
    wrong.mkdir(parents=True)
    (wrong / "F10126106.pdf").write_bytes(b"%PDF-1.4\nsheet 1")
    (wrong / "F10126106___DWG2.pdf").write_bytes(b"%PDF-1.4\nsheet 2")
    organized = {"F10126106": [wrong / "F10126106.pdf"],
                 "F10126106___DWG2": [wrong / "F10126106___DWG2.pdf"]}
    planned = {"F10126106": [("A", "F10126106 Part")],
               "F10126106___DWG2": [("A", "F10126106 Part")]}

    counts, review = reconcile_tree(organized, planned, out, False,
                                    lambda m: None, FolderMoves())

    assert counts["moved"] == 1
    assert review == []
    assert (out / "A" / "F10126106 Part" / "F10126106.pdf").is_file()
    assert (out / "A" / "F10126106 Part" / "F10126106___DWG2.pdf").is_file()
    assert not wrong.exists()


def test_repair_keeps_a_root_whole_when_a_child_is_misfiled_into_it(tmp_path,
                                                                   make_pdf):
    # End to end: a child PDF moved into another root's folder must not carry
    # that root's own PDF and subtree into the other root's child folder, and a
    # second repair must not churn (the pre-fix run renamed/moved every time).
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126000.pdf",
             ["FERMI PART LIST", "F10197062 CHILD PART", "NAME", "Other root"])
    make_pdf(src / "F10197062.pdf", ["NAME", "Child part"])
    make_pdf(src / "F10126999.pdf",
             ["FERMI PART LIST", "F10197063 OTHER CHILD", "NAME",
              "Parent part"])
    make_pdf(src / "F10197063.pdf", ["NAME", "Other child"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)
    child = next(out.rglob("F10197062.pdf"))
    parent_folder = next(p for p in out.iterdir() if p.name.startswith("F10126999"))
    self_child_folder = next(p for p in out.rglob("F10197063 Other child"))
    shutil.move(str(child), str(parent_folder / child.name))
    shutil.rmtree(str(child.parent))
    assert not child.exists()

    lines = []
    ctx = run_repair(out, dry_run=False, log=lines.append, jobs=1)

    assert (parent_folder / "F10126999.pdf").is_file()
    assert (self_child_folder / "F10197063.pdf").is_file()
    other_root = next(p for p in out.iterdir() if p.name.startswith("F10126000"))
    assert not list(other_root.rglob("F10126999.pdf")), "root was buried"
    assert any("F10197062" in line for line in ctx["repair"]["review"])
    assert ctx["repair_required"] is True

    before = sorted(str(p) for p in out.rglob("*"))
    again = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)
    assert sorted(str(p) for p in out.rglob("*")) == before
    assert again["repair"]["renamed"] == 0
    assert again["repair"]["moved"] == 0


def test_repair_cleanup_warns_when_rmtree_fails(tmp_path, monkeypatch):
    # A staging dir that cannot be removed must warn, not raise: the run has
    # already done its work by then.
    import shutil

    from fermi_organizer import runmodes

    staging = tmp_path / "fermi_repair_x"
    staging.mkdir()
    monkeypatch.setattr(runmodes.shutil, "rmtree",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    logged = []
    runmodes.repair_cleanup({"staging_dir": str(staging)}, logged.append)
    assert any("could not remove repair staging" in m for m in logged)
    assert staging.is_dir()
    monkeypatch.undo()
    shutil.rmtree(staging)


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_reconcile_move_refuses_a_linked_destination(tmp_path, make_pdf):
    # A move into a planned folder that sits under a junction writes the whole
    # subtree outside the tree. The move must be refused and reported, leaving
    # the stale copy in place.
    import subprocess

    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    outside = tmp_path / "outside"
    outside.mkdir()
    out = tmp_path / "out"
    (out / "OLD").mkdir(parents=True)
    make_pdf(out / "OLD" / "F10126106.pdf", ["NAME", "WIDGET"])
    link = out / "link"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")

    organized = {"F10126106": [out / "OLD" / "F10126106.pdf"]}
    planned = {"F10126106": [("link", "NEW")]}
    logged = []
    try:
        counts, review = reconcile_tree(organized, planned, out, False,
                                        logged.append, FolderMoves())
        assert (out / "OLD" / "F10126106.pdf").is_file(), "stale copy was moved"
        assert not (outside / "NEW").exists(), "move escaped the output tree"
        assert counts["moved"] == 0
        assert counts["review"] == 1
        assert any("junction" in line for line in logged)
        assert any("refused" in line for line in review)
    finally:
        os.rmdir(link)


@pytest.mark.skipif(os.name != "nt", reason="prefixed paths are Windows-specific")
def test_reconcile_removal_deletes_through_a_prefixed_root(tmp_path, make_pdf,
                                                          monkeypatch):
    # The delete must call shutil.rmtree with a prefixed root, or a folder whose
    # child sits past MAX_PATH fails with WinError 3 (hit on the real tree).
    # Driven through reconcile_tree, so a refactor that drops _native_tree fails.
    import shutil as _shutil

    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    (out / "PLANNED").mkdir(parents=True)
    (out / "OLD").mkdir()
    make_pdf(out / "PLANNED" / "F10126106.pdf", ["NAME", "WIDGET"])
    _shutil.copy2(out / "PLANNED" / "F10126106.pdf", out / "OLD" / "F10126106.pdf")
    organized = {"F10126106": [out / "OLD" / "F10126106.pdf",
                                out / "PLANNED" / "F10126106.pdf"]}
    planned = {"F10126106": [("PLANNED",)]}
    calls = []
    real = _shutil.rmtree

    def spy(path, *a, **k):
        calls.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(_shutil, "rmtree", spy)
    counts, review = reconcile_tree(organized, planned, out, False,
                                    lambda m: None, FolderMoves())
    assert review == [], review
    assert counts["removed"] == 1
    assert calls, "the duplicate folder was not removed through rmtree"
    assert calls[0].startswith("\\\\?\\"), calls[0]


def test_reconcile_refuses_a_folder_holding_a_sibling_sheet(tmp_path):
    # Sheet siblings of one base are different drawings with their own planned
    # folders, so a folder holding both cannot be moved onto either of them:
    # the move would bury one sheet under the other's name.
    from fermi_organizer.fsops import FolderMoves, reconcile_tree

    out = tmp_path / "out"
    wrong = out / "WRONG" / "F10126106 Sheet one"
    wrong.mkdir(parents=True)
    (wrong / "F10126106_A___DWG1.pdf").write_bytes(b"%PDF-1.4\nsheet 1")
    (wrong / "F10126106_A___DWG2.pdf").write_bytes(b"%PDF-1.4\nsheet 2")
    organized = {"F10126106_A___DWG1": [wrong / "F10126106_A___DWG1.pdf"],
                 "F10126106_A___DWG2": [wrong / "F10126106_A___DWG2.pdf"]}
    planned = {"F10126106_A___DWG1": [("A", "F10126106 Sheet one")],
               "F10126106_A___DWG2": [("A", "F10126106 Sheet two")]}
    logged = []

    counts, review = reconcile_tree(organized, planned, out, False,
                                    logged.append, FolderMoves())

    assert counts["moved"] == 0
    assert review and all("refused" in r for r in review)
    assert (wrong / "F10126106_A___DWG1.pdf").is_file()
    assert (wrong / "F10126106_A___DWG2.pdf").is_file()
    assert not (out / "A").exists()
    assert any("folder shared with F10126106_A___DWG2.pdf" in m for m in logged)


def test_repair_promotes_an_archived_sheet_with_no_live_twin(tmp_path, make_pdf):
    # The archive holds a full revision of a sheet set, but the tree only has
    # sheet one. Sheet two has no live same-sheet twin, so it never enters the
    # supersede pairs - it is promoted as a new drawing. It must still count as
    # promoted and have its archive source cleared, or _superseded/ keeps a
    # byte-identical duplicate of a live drawing forever.
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "F10126106_A___DWG1.pdf",
             ["FERMI PART LIST", "F10126107 CHILD PART", "NAME", "Sheet one"])
    make_pdf(src / "F10126106_A___DWG2.pdf",
             ["FERMI PART LIST", "F10126108 CHILD PART", "NAME", "Sheet two"])
    make_pdf(src / "F10126107.pdf", ["NAME", "Child one"])
    make_pdf(src / "F10126108.pdf", ["NAME", "Child two"])
    out = tmp_path / "out"
    run_full(src, out, False, lambda m: None, jobs=1)

    # Sheet two's live copy is gone (an older build's tree, or a hand edit).
    for pdf in out.rglob("F10126106_A___DWG2.pdf"):
        pdf.unlink()

    sup = out / "_superseded"
    sup.mkdir(exist_ok=True)
    for sheet in ("1", "2"):
        make_pdf(tmp_path / f"sheet{sheet}.pdf",
                 ["FERMI PART LIST", f"F1012610{6 + int(sheet)} CHILD PART",
                  "NAME", f"Sheet {sheet}"])
        shutil.copy2(tmp_path / f"sheet{sheet}.pdf",
                     sup / f"1.1.2.0 F10126106-B___DWG{sheet}.pdf")

    ctx = run_repair(out, dry_run=False, log=lambda m: None, jobs=1)

    assert ctx["repair"]["promoted"] == 2
    live = {Path(p).name.lower() for p in _live_paths(out)}
    assert {"f10126106_b___dwg1.pdf", "f10126106_b___dwg2.pdf"} <= live
    archived = {p.name.lower() for p in sup.glob("*.pdf")}
    assert "1.1.2.0 f10126106-b___dwg2.pdf" not in archived
