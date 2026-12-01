"""Unit tests: system-dir convention, output tree scan, superseded copies."""
import os
from pathlib import Path

import pytest

from fermi_organizer import fsops, treescan
from fermi_organizer.config import canonical_stem
from fermi_organizer.fsops import (
    RUN_LOCK_NAME,
    LockLostError,
    LockUnavailableError,
    RunLockedError,
    abandon_run_lock,
    acquire_run_lock,
    build_pdf_index,
    copy_orphans,
    copy_superseded,
    copy_watermarked_duplicates,
    find_organized_pdfs,
    is_system_dir,
    place_files,
    release_run_lock,
    remove_empty_dirs,
    retire_adopted_orphans,
    run_lock_lost,
    scan_output_tree,
    sweep_stale_claims,
    sweep_supersede_staging,
    _has_linked_ancestor,
)


def test_run_lock_acquire_and_release(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    logged = []

    lock = acquire_run_lock(out, False, logged.append)

    assert lock is not None and lock.name == RUN_LOCK_NAME
    assert lock.is_file()
    assert logged == []
    release_run_lock(lock)
    assert not lock.exists()


def test_run_lock_second_holder_refused_while_live(tmp_path):
    # Our own PID is alive, so a second acquire must refuse (this is also
    # what a concurrent second process observes).
    out = tmp_path / "out"
    out.mkdir()
    lock = acquire_run_lock(out, False, lambda m: None)
    try:
        with pytest.raises(RunLockedError):
            acquire_run_lock(out, False, lambda m: None)
    finally:
        release_run_lock(lock)
    # After release the tree is acquirable again.
    lock2 = acquire_run_lock(out, False, lambda m: None)
    release_run_lock(lock2)


def test_run_lock_stale_same_host_stolen(tmp_path):
    import json
    import socket
    import time

    from fermi_organizer.fsops import RUN_LOCK_STALE_SECS

    out = tmp_path / "out"
    out.mkdir()
    lock_path = out / RUN_LOCK_NAME
    lock_path.write_text(json.dumps({"pid": 2 ** 30,
                                     "host": socket.gethostname(),
                                     "created": 0.0}), encoding="utf-8")
    old = time.time() - RUN_LOCK_STALE_SECS - 60
    os.utime(lock_path, (old, old))
    logged = []

    lock = acquire_run_lock(out, False, logged.append)

    assert lock is not None
    assert any("stale run lock" in m for m in logged)
    release_run_lock(lock)


def test_run_lock_fresh_or_garbage_refused(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / RUN_LOCK_NAME).write_text('{"pid": 1234, "host": "some-other-host"}',
                                     encoding="utf-8")
    with pytest.raises(RunLockedError):
        acquire_run_lock(out, False, lambda m: None)
    (out / RUN_LOCK_NAME).write_text("not json{{", encoding="utf-8")
    with pytest.raises(RunLockedError):
        acquire_run_lock(out, False, lambda m: None)


def test_run_lock_creates_missing_output_dir_and_locks(tmp_path):
    # A missing output folder is not "nothing to protect": the post-work
    # read-modify-writes the shared workbook + history sidecar there, so the
    # folder is created up front and the lock covers those writes. Silent
    # (golden-log contract).
    out = tmp_path / "fresh"
    logged = []

    lock = acquire_run_lock(out, True, logged.append)

    assert lock is not None and lock.parent == out and lock.is_file()
    with pytest.raises(RunLockedError):
        acquire_run_lock(out, True, logged.append)
    release_run_lock(lock)
    assert logged == []
    assert out.is_dir()
    assert not (out / RUN_LOCK_NAME).exists()


def test_run_lock_heartbeat_refreshes_while_held(tmp_path, monkeypatch):
    # A live holder re-touches its lock so a long run never looks stealable;
    # release stops the heartbeat. Wait for the beat instead of sleeping a
    # fixed interval: a loaded runner can stall the daemon thread past 0.25 s,
    # which made this the one test that could fail without a code defect.
    import time

    monkeypatch.setattr(fsops, "RUN_LOCK_HEARTBEAT_SECS", 0.05)
    out = tmp_path / "out"
    out.mkdir()

    lock = acquire_run_lock(out, False, lambda m: None)
    first = os.path.getmtime(lock)
    deadline = time.time() + 5.0
    while time.time() < deadline and os.path.getmtime(lock) <= first:
        time.sleep(0.01)
    assert os.path.getmtime(lock) > first
    assert str(lock) in fsops._heartbeats
    release_run_lock(lock)
    assert str(lock) not in fsops._heartbeats
    assert not lock.exists()


def test_release_run_lock_leaves_a_stolen_lock_alone(tmp_path):
    # Review finding: release unlinked the path without comparing our token, so
    # a run that resumed after its lock was stolen (paused past the stale
    # window) deleted the new holder's lock on the way out - handing the tree
    # to a third run. The token is already in _heartbeats; compare it.
    import json

    out = tmp_path / "out"
    out.mkdir()
    lock = acquire_run_lock(out, False, lambda m: None)
    stolen = json.dumps({"pid": 424242, "host": "other",
                         "created": 0.0}).encode("utf-8")
    lock.write_bytes(stolen)
    assert run_lock_lost(lock) is True

    release_run_lock(lock)

    assert lock.exists()               # the stealer's lock survives
    assert lock.read_bytes() == stolen


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_build_pdf_index_skips_directory_junctions(tmp_path, make_pdf):
    # Review finding: rglob descends through junctions, so PDFs from outside
    # the input folder were indexed as drawings of it and republished while the
    # log said "Skipped 0 PDF(s) that are symlinks".
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    make_pdf(outside / "F10126106.pdf", ["NAME", "OUTSIDE PART"])
    inp = tmp_path / "in"
    inp.mkdir()
    make_pdf(inp / "F10126999.pdf", ["NAME", "INSIDE PART"])

    link = inp / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    try:
        logged = []
        index, _dupes = build_pdf_index(inp, logged.append)
        assert set(index) == {"F10126999"}
        assert "Skipped 1 linked folder(s)" in "\n".join(logged)
    finally:
        os.rmdir(link)


def test_remove_empty_dirs_prunes_linked_folders(tmp_path, monkeypatch):
    # A linked folder is not part of the tree: its empty descendants must not
    # be swept, even when the link itself resolves to a directory.
    root = tmp_path / "out"
    (root / "a" / "empty").mkdir(parents=True)
    (root / "linked" / "empty").mkdir(parents=True)
    real_is_link = fsops._is_dir_link
    monkeypatch.setattr(fsops, "_is_dir_link",
                        lambda p: p == root / "linked" or real_is_link(p))

    assert remove_empty_dirs(root, False, lambda m: None) == 2
    assert not (root / "a").exists()
    assert (root / "linked" / "empty").is_dir()


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_remove_empty_dirs_does_not_descend_junctions(tmp_path):
    # rglob follows junctions and would rmdir empty directories outside the
    # output tree; the prune-first walk must leave both the target and the
    # junction alone.
    import subprocess

    outside = tmp_path / "outside"
    (outside / "empty").mkdir(parents=True)
    root = tmp_path / "out"
    root.mkdir()
    link = root / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    try:
        assert remove_empty_dirs(root, False, lambda m: None) == 0
        assert (outside / "empty").is_dir()
        assert link.is_dir()
    finally:
        os.rmdir(link)


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_folder_removable_refuses_a_junction_in_the_subtree(tmp_path):
    # The twin check must not see files through a junction: they are not copies
    # the plan put in the tree, and rmtree would act on the link.
    import subprocess

    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "F10126106.pdf").write_bytes(b"same")
    dup = root / "OLD"
    dup.mkdir()
    (dup / "F10126106.pdf").write_bytes(b"same")
    planned = {"F10126106": [("NEW",)]}
    (root / "NEW").mkdir()
    (root / "NEW" / "F10126106.pdf").write_bytes(b"same")

    link = dup / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    try:
        ok, reason = fsops._folder_removable(dup, planned, root)
        assert ok is False
        assert "junction" in reason
    finally:
        os.rmdir(link)


@pytest.mark.skipif(os.name != "posix", reason="chmod hides a directory only on POSIX")
def test_move_folder_refuses_an_unreadable_subtree(tmp_path):
    # os.walk skips a level it cannot list; the guard must refuse instead, or a
    # link hidden there (and the subtree itself) would move unseen.
    out = tmp_path / "out"
    folder = out / "F10126106 PARENT PART"
    hidden = folder / "unreadable"
    hidden.mkdir(parents=True)
    (hidden / "F10126107.pdf").write_bytes(b"child")
    hidden.chmod(0o000)
    try:
        logged = []
        moved = {}
        target = out / "F10126106 RENAMED PART"
        assert fsops._move_folder("F10126106", folder, target, out, False,
                                  logged.append, moved, {}, None) is False
        assert "cannot list the whole subtree" in "\n".join(logged)
        assert folder.is_dir() and not target.exists()
    finally:
        hidden.chmod(0o755)


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_move_folder_refuses_a_junction_inside_the_subtree(tmp_path):
    # The guard must refuse before the move, and must not descend through the
    # junction to notice it (rglob would; the walk is prune-first).
    import subprocess

    out = tmp_path / "out"
    folder = out / "F10126106 PARENT PART"
    (folder / "nested").mkdir(parents=True)
    (folder / "nested" / "F10126107.pdf").write_bytes(b"child")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "F10126108.pdf").write_bytes(b"foreign")

    link = folder / "nested" / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    try:
        logged = []
        moved = {}
        target = out / "F10126106 RENAMED PART"
        assert fsops._move_folder("F10126106", folder, target, out, False,
                                  logged.append, moved, {}, None) is False
        assert folder.is_dir()
        assert not target.exists()
        assert "symlink/junction" in "\n".join(logged)
        assert moved == {}
    finally:
        os.rmdir(link)


def test_run_lock_write_failure_cleans_up_and_refuses(tmp_path, monkeypatch):
    # A failed lock write must not leak the O_EXCL-created file, and it must
    # refuse the run: a run that cannot take the lock does not proceed
    # unlocked (two processes against one output interleave placement).
    out = tmp_path / "out"
    out.mkdir()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(fsops.json, "dumps", boom)
    logged = []

    with pytest.raises(LockUnavailableError) as exc:
        acquire_run_lock(out, False, logged.append)
    assert "could not write run lock" in str(exc.value)
    assert not (out / RUN_LOCK_NAME).exists()
    # A later run is not refused by the leaked file.
    monkeypatch.undo()
    lock = acquire_run_lock(out, False, logged.append)
    assert lock is not None
    release_run_lock(lock)


def test_run_lock_create_failure_refuses(tmp_path, monkeypatch):
    # Any OSError other than FileExistsError (ACL denial, EMFILE, a share that
    # rejects O_EXCL) refuses the run instead of continuing unlocked.
    out = tmp_path / "out"
    out.mkdir()

    def boom(*a, **k):
        raise PermissionError("ACL denies the lock name")

    monkeypatch.setattr(fsops.os, "open", boom)
    with pytest.raises(LockUnavailableError) as exc:
        acquire_run_lock(out, False, lambda m: None)
    assert "could not create run lock" in str(exc.value)
    assert not (out / RUN_LOCK_NAME).exists()


def test_run_lock_heartbeat_start_failure_cleans_up(tmp_path, monkeypatch):
    # Thread.start() failing after creation must not leak a fresh lock that
    # refuses later runs until stale, and must refuse this run.
    import threading

    def boom(self):
        raise RuntimeError("can't start thread")

    monkeypatch.setattr(threading.Thread, "start", boom)
    out = tmp_path / "out"
    out.mkdir()
    logged = []
    with pytest.raises(LockUnavailableError) as exc:
        acquire_run_lock(out, False, logged.append)
    assert "heartbeat" in str(exc.value)
    assert not (out / RUN_LOCK_NAME).exists()
    assert str(out / RUN_LOCK_NAME) not in fsops._heartbeats
    # A later run is not refused by the leaked file.
    monkeypatch.undo()
    lock = acquire_run_lock(out, False, logged.append)
    assert lock is not None
    release_run_lock(lock)


def test_heartbeat_beat_refreshes_only_own_token(tmp_path):
    # Ownership-checked refresh: our token is re-touched; foreign content is
    # never touched (a steal racing the beat must not get a fresh mtime).
    import time

    from fermi_organizer.fsops import _heartbeat_beat

    out = tmp_path / "out"
    out.mkdir()
    lock = acquire_run_lock(out, False, lambda m: None)
    try:
        token = lock.read_bytes()
        old = time.time() - 100
        os.utime(lock, (old, old))
        assert _heartbeat_beat(lock, token) is True
        assert os.path.getmtime(lock) > old
        # Simulate a steal: foreign bytes with an old mtime.
        lock.write_bytes(b'{"pid": 999999, "host": "stealer"}')
        os.utime(lock, (old, old))
        assert _heartbeat_beat(lock, token) is False
        assert os.path.getmtime(lock) == old
        # Vanished file: assume stolen, never touch.
        lock.unlink()
        assert _heartbeat_beat(lock, token) is False
        assert not lock.exists()
    finally:
        abandon_run_lock(lock)
    assert not run_lock_lost(lock)


def test_heartbeat_flags_loss_on_steal(tmp_path, monkeypatch):
    # End to end: replacing the lock content trips the flag on the next beat.
    import time

    monkeypatch.setattr(fsops, "RUN_LOCK_HEARTBEAT_SECS", 0.05)
    out = tmp_path / "out"
    out.mkdir()
    lock = acquire_run_lock(out, False, lambda m: None)
    try:
        assert run_lock_lost(lock) is False
        assert run_lock_lost(None) is False
        lock.write_bytes(b'{"pid": 999999, "host": "stealer"}')
        deadline = time.time() + 5
        while not run_lock_lost(lock) and time.time() < deadline:
            time.sleep(0.05)
        assert run_lock_lost(lock) is True
    finally:
        # Abandon, not release: the file is the stealer's now.
        abandon_run_lock(lock)
    assert lock.read_bytes() == b'{"pid": 999999, "host": "stealer"}'


def test_sweep_stale_claims(tmp_path):
    import time

    from fermi_organizer.fsops import RUN_LOCK_STALE_SECS

    out = tmp_path / "out"
    out.mkdir()
    old_claim = out / f"{RUN_LOCK_NAME}.claim.1234"
    old_claim.write_text("stale", encoding="utf-8")
    old = time.time() - RUN_LOCK_STALE_SECS - 60
    os.utime(old_claim, (old, old))
    fresh_claim = out / f"{RUN_LOCK_NAME}.claim.5678"
    fresh_claim.write_text("live-steal?", encoding="utf-8")
    decoy = out / f"{RUN_LOCK_NAME}.claim.abc"
    decoy.write_text("not-a-claim", encoding="utf-8")

    logged = []
    sweep_stale_claims(out, False, logged.append)
    assert not old_claim.exists()
    assert fresh_claim.is_file()  # fresh: may be a live stealer, never touch
    assert decoy.is_file()  # wrong shape: not ours
    assert any("lock claim" in m for m in logged)

    # Dry-run reports without touching.
    old_claim.write_text("stale", encoding="utf-8")
    os.utime(old_claim, (old, old))
    logged = []
    sweep_stale_claims(out, True, logged.append)
    assert old_claim.is_file()
    assert any("DRY-RUN" in m and "lock claim" in m for m in logged)

    # Missing dir: silent no-op.
    sweep_stale_claims(tmp_path / "nope", False, logged.append)


def test_place_files_aborts_when_lock_stolen_mid_run(tmp_path, monkeypatch):
    # A steal landing mid-placement stops at the next folder: LockLostError
    # with no further writes after the steal point.
    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "src"
    src.mkdir()
    index = {}
    for stem in ("P", "A", "B"):
        p = src / f"{stem}.pdf"
        p.write_bytes(b"%PDF")
        index[stem] = p
    children = {"P": {"A", "B"}}
    folder_names = {"P": "P Parent", "A": "A Child", "B": "B Child"}

    lock = acquire_run_lock(out, False, lambda m: None)
    real_copyfileobj = fsops.shutil.copyfileobj
    calls = []

    def stealing_copyfileobj(fsrc, fdst, *a, **k):
        out_ = real_copyfileobj(fsrc, fdst, *a, **k)
        calls.append(fdst)
        if len(calls) == 1:
            fsops._heartbeats[str(lock)][2].set()  # stealer strikes mid-run
        return out_

    monkeypatch.setattr(fsops.shutil, "copyfileobj", stealing_copyfileobj)
    logged = []
    try:
        with pytest.raises(LockLostError):
            place_files(children, ["P"], index, out, False, logged.append,
                        names_of={}, folder_names=folder_names, lock=lock)
        assert any("lock lost" in m for m in logged)
    finally:
        abandon_run_lock(lock)
    # Exactly the first folder's copy exists; the stolen run wrote nothing more.
    assert sorted(p.name for p in out.rglob("*.pdf")) == ["P.pdf"]


def test_place_files_sees_file_steal_without_heartbeat_tick(tmp_path):
    # Synchronous detection: the lock file is replaced (a completed steal)
    # with the 600 s heartbeat never firing and the flag never set — the
    # first folder check still aborts with nothing written.
    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "src"
    src.mkdir()
    index = {}
    for stem in ("P", "A"):
        p = src / f"{stem}.pdf"
        p.write_bytes(b"%PDF")
        index[stem] = p
    children = {"P": {"A"}}
    folder_names = {"P": "P Parent", "A": "A Child"}

    logged = []
    lock = acquire_run_lock(out, False, logged.append)
    try:
        assert run_lock_lost(lock) is False  # ours, no tick needed
        lock.write_bytes(b'{"pid": 999999, "host": "stealer"}')
        with pytest.raises(LockLostError):
            place_files(children, ["P"], index, out, False, logged.append,
                        names_of={}, folder_names=folder_names, lock=lock)
        assert any("lock lost" in m for m in logged)
    finally:
        abandon_run_lock(lock)
    assert list(out.rglob("*.pdf")) == []


def test_run_lock_lost_missing_file_reads_as_lost(tmp_path):
    # Fail closed: a lock path holding nothing readable is not ours
    # (mid-steal the rename/unlink window leaves exactly this).
    out = tmp_path / "out"
    out.mkdir()
    lock = acquire_run_lock(out, False, lambda m: None)
    try:
        assert run_lock_lost(lock) is False
        lock.unlink()
        assert run_lock_lost(lock) is True
    finally:
        abandon_run_lock(lock)


def test_is_system_dir_convention():
    # System directories start with '_'
    assert is_system_dir("_superseded")
    assert is_system_dir("_orphans")
    assert is_system_dir("_anything")
    assert is_system_dir("_")
    assert is_system_dir("__double_underscore")

    # Regular directories
    assert not is_system_dir("F10126106 Assembly")
    assert not is_system_dir("Output")
    assert not is_system_dir("output")
    assert not is_system_dir("subfolder")

    # Underscore not at start
    assert not is_system_dir("F10126106_Assembly")
    assert not is_system_dir("a_b_c")

    # Edge cases
    assert not is_system_dir("")


def test_scan_output_tree_categorizes_by_system_dir(tmp_path):
    (tmp_path / "F10126106 Assembly").mkdir()
    (tmp_path / "_superseded").mkdir()
    (tmp_path / "_orphans").mkdir()
    (tmp_path / "_scratch").mkdir()
    tree_pdf = tmp_path / "F10126106 Assembly" / "F10126106.pdf"
    root_pdf = tmp_path / "F10126107.pdf"
    sup_pdf = tmp_path / "_superseded" / "F10126106.pdf"
    orph_pdf = tmp_path / "_orphans" / "F10126108.pdf"
    hidden_pdf = tmp_path / "_scratch" / "F10126109.pdf"
    for p in (tree_pdf, root_pdf, sup_pdf, orph_pdf, hidden_pdf):
        p.write_bytes(b"%PDF")

    out = scan_output_tree(tmp_path)

    assert set(out) == {"tree", "sup", "orph"}
    assert set(out["tree"]) == {tree_pdf}
    # A PDF at the output root was never placed there (place_files writes
    # into stem folders only): in-place runs leave input originals at the root.
    assert root_pdf not in out["tree"] + out["sup"] + out["orph"]
    assert out["sup"] == [sup_pdf]
    assert out["orph"] == [orph_pdf]
    assert hidden_pdf not in out["tree"] + out["sup"] + out["orph"]

    # The categorization has one implementation: walk_output_tree. The scan is
    # that walk without 'dirs', which the workbook reads from the same pass.
    walk = treescan.walk_output_tree(tmp_path)
    assert {k: walk[k] for k in ("tree", "sup", "orph")} == out
    assert set(walk["dirs"]) == {
        tmp_path / "F10126106 Assembly", tmp_path / "_superseded",
        tmp_path / "_orphans", tmp_path / "_scratch"}


def test_build_pdf_index_classification_warnings_and_order(tmp_path):
    for d in ("sub", "sub2", "Output", "_orphans"):
        (tmp_path / d).mkdir()
    for rel in ("F10126106.pdf", os.path.join("sub", "F10126107.pdf"),
                os.path.join("sub2", "F10126106.pdf"), "notes.pdf",
                os.path.join("Output", "F10126108.pdf"),
                os.path.join("_orphans", "F10126109.pdf"),
                "F10126110_ABC.pdf", "F10126111__CHK.pdf",
                "F10126112_AA.pdf"):
        (tmp_path / rel).write_bytes(b"%PDF")

    lines = []
    index, duplicates = build_pdf_index(tmp_path, lines.append)

    assert sorted(index) == ["F10126106", "F10126107", "F10126110_ABC",
                             "F10126111__CHK", "F10126112_AA"]
    assert index["F10126106"] == tmp_path / "F10126106.pdf"
    assert index["F10126107"] == tmp_path / "sub" / "F10126107.pdf"
    assert duplicates["F10126106"] == [tmp_path / "sub2" / "F10126106.pdf"]
    # Two-letter revisions (AA) are ranked now, so they are not "unusual";
    # a three-letter token still is.
    assert lines == [
        "Skipped 1 PDF(s) under the output tree (organized copies are never input)",
        "Skipped 1 PDF(s) under _-prefixed folders (system dirs are never input)",
        "WARNING: 1 duplicate stem(s) across input subfolders (shallowest path kept):",
        f"  {'sub2' + os.sep + 'F10126106.pdf'}  (kept F10126106.pdf)",
        "Ignored 1 PDF(s) with non-part filenames:",
        "  notes.pdf",
        "WARNING: 1 stem(s) with unrecognized revision token (rank treated as 0):",
        "  F10126110_ABC",
    ]


def test_build_pdf_index_prefers_shallowest_over_nested_tree_copy(tmp_path):
    # The nested organized copy sorts first (folder name < file name), so
    # without the shallowest rule it would shadow the input original.
    tree_dir = tmp_path / "F10126106 Assembly"
    tree_dir.mkdir()
    loose = tmp_path / "F10126106.pdf"
    nested = tree_dir / "F10126106.pdf"
    loose.write_bytes(b"original")
    nested.write_bytes(b"tree copy")

    lines = []
    index, duplicates = build_pdf_index(tmp_path, lines.append)

    assert index["F10126106"] == loose
    assert duplicates["F10126106"] == [nested]
    text = "\n".join(lines)
    assert "shallowest path kept" in text
    assert f"kept {loose.name}" in text


def test_build_pdf_index_exclude_skips_output_subtree_by_path(tmp_path):
    # An output folder with a custom name inside the input tree is excluded
    # by resolved path, not just by the top-level "Output/" convention.
    tree_dir = tmp_path / "Organizer Output" / "F10126106 Assembly"
    tree_dir.mkdir(parents=True)
    loose = tmp_path / "F10126106.pdf"
    nested = tree_dir / "F10126107.pdf"
    loose.write_bytes(b"original")
    nested.write_bytes(b"tree copy")

    lines = []
    index, _duplicates = build_pdf_index(
        tmp_path, lines.append, exclude=tmp_path / "Organizer Output")

    assert sorted(index) == ["F10126106"]
    assert "under the output tree" in "\n".join(lines)


def test_build_pdf_index_exclude_ignores_outside_and_equal_paths(tmp_path):
    # exclude outside the input (the usual separate-tree layout) and
    # exclude == folder (in-place default) are both no-ops.
    (tmp_path / "F10126106.pdf").write_bytes(b"%PDF")
    outside = tmp_path / "elsewhere"

    index, _duplicates = build_pdf_index(tmp_path, None, exclude=outside)
    assert sorted(index) == ["F10126106"]

    index, _duplicates = build_pdf_index(tmp_path, None, exclude=tmp_path)
    assert sorted(index) == ["F10126106"]


def test_copy_superseded_skip_vs_overwrite(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    old_pdf = src / "F10126106.pdf"
    old_pdf.write_text("v1")
    out = tmp_path / "out"
    out.mkdir()
    target = out / "_superseded" / "F10126106.pdf"
    logged = []

    n, archived = copy_superseded({"F10126106": old_pdf}, out, False, logged.append)
    assert (n, archived) == (1, {"F10126106"})
    assert target.read_text() == "v1"

    # overwrite=False: existing archive with different bytes is skipped and
    # does NOT count as archived (it must not retire a parked orphan).
    target.write_text("v2")
    n, archived = copy_superseded({"F10126106": old_pdf}, out, False, logged.append)
    assert (n, archived) == (0, set())
    assert target.read_text() == "v2"
    assert "archive already exists with different content" in "\n".join(logged)

    # overwrite=True: differing bytes archive under a suffix, never clobber.
    n, archived = copy_superseded({"F10126106": old_pdf}, out, False, logged.append,
                                  overwrite=True)
    assert (n, archived) == (1, {"F10126106"})
    assert target.read_text() == "v2"
    assert (out / "_superseded" / "F10126106.1.pdf").read_text() == "v1"

    # overwrite=True with identical content: the suffixed copy is reused,
    # so repeat runs do not grow suffixes.
    n, archived = copy_superseded({"F10126106": old_pdf}, out, False, logged.append,
                                  overwrite=True)
    assert (n, archived) == (1, {"F10126106"})
    assert (out / "_superseded" / "F10126106.1.pdf").read_text() == "v1"
    assert not (out / "_superseded" / "F10126106.2.pdf").exists()

    # overwrite=False with an identical existing archive counts as archived.
    target.write_text("v1")
    n, archived = copy_superseded({"F10126106": old_pdf}, out, False, logged.append)
    assert (n, archived) == (0, {"F10126106"})


def test_copy_superseded_identical_archive_not_recopied_every_run(tmp_path, monkeypatch):
    # S-041: a repeat full run must not rewrite byte-identical archived PDFs
    # (multi-hundred-MB scanned sheets); the stem still counts as archived so
    # orphan retirement stays gated on verified bytes.
    src = tmp_path / "in"
    src.mkdir()
    old_pdf = src / "F10126106.pdf"
    old_pdf.write_text("v1")
    out = tmp_path / "out"
    out.mkdir()
    copy_superseded({"F10126106": old_pdf}, out, False, lambda m: None,
                    overwrite=True)
    calls = []
    monkeypatch.setattr(fsops, "_copy_atomic",
                        lambda src, dst: calls.append(src))
    logged = []

    n, archived = copy_superseded({"F10126106": old_pdf}, out, False,
                                  logged.append, overwrite=True)

    assert (n, archived) == (1, {"F10126106"})
    assert calls == []
    assert "already identical" in "\n".join(logged)


def test_copy_watermarked_identical_archive_not_recopied(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    w1 = src / "F10126106.pdf"
    w1.write_text("wm")
    out = tmp_path / "out"
    out.mkdir()
    copy_watermarked_duplicates([w1], out, False, lambda m: None)
    calls = []
    monkeypatch.setattr(fsops, "_copy_atomic",
                        lambda src, dst: calls.append(src))
    logged = []

    n = copy_watermarked_duplicates([w1], out, False, logged.append)

    assert n == 1
    assert calls == []
    assert "already identical" in "\n".join(logged)


def test_copy_superseded_symlink_target_not_archived(tmp_path):
    # A live symlink at the archive destination marks nothing as archived:
    # retiring a parked orphan on it could delete the only copy.
    src = tmp_path / "in"
    src.mkdir()
    pdf = src / "F10126106.pdf"
    pdf.write_bytes(b"%PDF incoming")
    out = tmp_path / "out"
    target = out / "_superseded" / "F10126106.pdf"
    target.parent.mkdir(parents=True)
    referent = tmp_path / "elsewhere.pdf"
    referent.write_bytes(b"%PDF elsewhere")
    try:
        target.symlink_to(referent)
    except OSError:
        pytest.skip("symlink creation not permitted")

    logged = []
    n, archived = copy_superseded({"F10126106": pdf}, out, False, logged.append)

    assert (n, archived) == (0, set())
    assert "F10126106: copy skipped (symlink refused)" in "\n".join(logged)
    assert referent.read_bytes() == b"%PDF elsewhere"


def test_resolve_archive_target_ignores_stale_filecmp_cache(tmp_path):
    # filecmp.cmp answers from a path+stat cache: a re-written archive with
    # unchanged size/mtime still reads as equal, which would discard the
    # changed revision. resolve_archive_target must not consult that cache.
    import filecmp

    sup = tmp_path / "_superseded"
    sup.mkdir(parents=True)
    src = tmp_path / "F10126106.pdf"
    src.write_bytes(b"AAAA")
    target = sup / "F10126106.pdf"
    target.write_bytes(b"AAAA")
    os.utime(src, (1_000_000_000, 1_000_000_000))
    os.utime(target, (1_000_000_000, 1_000_000_000))
    assert filecmp.cmp(fsops._native(target), fsops._native(src), shallow=False)

    target.write_bytes(b"BBBB")
    os.utime(target, (1_000_000_000, 1_000_000_000))
    # Stale cache hit: same paths, same size, same mtime, different bytes.
    assert filecmp.cmp(fsops._native(target), fsops._native(src), shallow=False)

    resolved, already = fsops.resolve_archive_target(sup, src)
    assert not already
    assert resolved == sup / "F10126106.1.pdf"


def test_place_files_copy_failure_skips_file_continues_children(tmp_path, monkeypatch):
    folder = tmp_path / "out"
    parent_pdf = tmp_path / "F10126106.pdf"
    child_pdf = tmp_path / "F10126107.pdf"
    parent_pdf.write_bytes(b"%PDF")
    child_pdf.write_bytes(b"%PDF")
    index = {"F10126106": parent_pdf, "F10126107": child_pdf}
    children = {"F10126106": ["F10126107"]}
    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        if Path(fsrc.name).name == "F10126106.pdf":
            raise OSError("disk full")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []

    total = place_files(children, ["F10126106"], index, folder, False, logged.append)

    assert total == 1
    assert (folder / "F10126106" / "F10126107" / "F10126107.pdf").is_file()
    assert not (folder / "F10126106" / "F10126106.pdf").exists()
    text = "\n".join(logged)
    assert "WARNING: F10126106: copy failed" in text
    assert "FAILED 1 copy(ies) - see warnings above" in text


def test_place_files_valueerror_copy_failure_not_fatal(tmp_path, monkeypatch):
    # Embedded-NUL style hostile names raise ValueError before the syscall;
    # placement guards must degrade to a logged failure, not abort the run.
    folder = tmp_path / "out"
    parent_pdf = tmp_path / "F10126106.pdf"
    child_pdf = tmp_path / "F10126107.pdf"
    parent_pdf.write_bytes(b"%PDF")
    child_pdf.write_bytes(b"%PDF")
    index = {"F10126106": parent_pdf, "F10126107": child_pdf}
    children = {"F10126106": ["F10126107"]}
    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        # The staged write of the hostile drawing raises ValueError; the
        # guard must catch it like OSError.
        if Path(fsrc.name).name == "F10126106.pdf":
            raise ValueError("embedded null character")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []

    total = place_files(children, ["F10126106"], index, folder, False, logged.append)

    assert total == 1
    assert (folder / "F10126106" / "F10126107" / "F10126107.pdf").is_file()
    assert any("copy failed" in m for m in logged)
    assert "FAILED 1 copy(ies) - see warnings above" in "\n".join(logged)


def test_place_files_sanitizes_nul_name_to_safe_folder(tmp_path):
    # A PDF-extracted NAME containing NUL must not reach mkdir/copy2 at all:
    # sanitize_folder_name strips control chars, placement succeeds.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")
    logged = []

    total = place_files({"F10126106": []}, ["F10126106"],
                        {"F10126106": pdf}, folder, False, logged.append,
                        names_of={"F10126106": "BRACKET\x00ASSY"})

    assert total == 1
    assert (folder / "F10126106 BRACKETASSY" / "F10126106.pdf").is_file()
    assert not any("copy failed" in m for m in logged)


def test_place_files_mkdir_failure_skips_whole_subtree(tmp_path, monkeypatch):
    folder = tmp_path / "out"
    index = {}
    for stem in ("F10126106", "F10126107", "F10126108"):
        pdf = tmp_path / f"{stem}.pdf"
        pdf.write_bytes(b"%PDF")
        index[stem] = pdf
    children = {"F10126106": ["F10126107"], "F10126107": ["F10126108"]}

    def boom_mkdir(self, *args, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(Path, "mkdir", boom_mkdir)
    logged = []

    total = place_files(children, ["F10126106"], index, folder, False, logged.append)

    assert total == 0
    assert not folder.exists()
    text = "\n".join(logged)
    assert "WARNING: F10126106: copy failed" in text
    assert "FAILED 3 copy(ies) - see warnings above" in text


def test_place_files_refuses_when_over_copy_cap(tmp_path, monkeypatch):
    # A fan-out beyond MAX_PLANNED_COPIES must refuse placement entirely
    # (input untouched) instead of flooding the disk.
    folder = tmp_path / "out"
    index = {}
    for stem in ("F10126106", "F10126107", "F10126108"):
        pdf = tmp_path / f"{stem}.pdf"
        pdf.write_bytes(b"%PDF")
        index[stem] = pdf
    children = {"F10126106": ["F10126107"], "F10126107": ["F10126108"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 2)
    logged = []

    with pytest.raises(fsops.PlacementRefusedError) as exc:
        place_files(children, ["F10126106"], index, folder, False,
                    logged.append)

    assert exc.value.planned == 3
    assert not folder.exists()
    assert "placement refused" in "\n".join(logged)

    # At exactly the cap the placement still runs (the check is '>').
    logged.clear()
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 3)
    total = place_files(children, ["F10126106"], index, folder, False,
                        logged.append)
    assert total == 3
    assert (folder / "F10126106" / "F10126107" / "F10126108" /
            "F10126108.pdf").is_file()


def test_place_files_cap_counts_shared_subtree_at_true_depth(tmp_path,
                                                             monkeypatch):
    # Copy counts depend on depth (TREE_MAX_DEPTH truncation): a shared subtree
    # first counted near the depth limit must not be reused at a shallower
    # path, or the planned count slips under MAX_PLANNED_COPIES while the
    # actual placement copies more.
    folder = tmp_path / "out"
    index = {}
    for stem in ("F10126105", "F10126106", "F10126107", "F10126108",
                 "F10126109", "F10126110", "F10126111"):
        pdf = tmp_path / f"{stem}.pdf"
        pdf.write_bytes(b"%PDF")
        index[stem] = pdf
    # R1's chain reaches F10126109 at the depth limit (its tail is truncated);
    # R2 shares it at depth 1, where the whole tail is copied.
    children = {
        "F10126106": ["F10126107"],
        "F10126107": ["F10126108"],
        "F10126108": ["F10126109"],
        "F10126109": ["F10126110"],
        "F10126110": ["F10126111"],
        "F10126105": ["F10126109"],
    }
    monkeypatch.setattr(fsops, "TREE_MAX_DEPTH", 3)
    # True planned count is 8 (4 + 4); the stem-only memo answered 6.
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 6)
    logged = []

    # R1 (the deep chain) first: the undercount only happens when the shared
    # subtree is memoized from the truncated deep visit.
    with pytest.raises(fsops.PlacementRefusedError) as exc:
        place_files(children, ["F10126106", "F10126105"], index, folder,
                    False, logged.append)

    assert exc.value.planned == 8
    assert not folder.exists()
    assert "placement refused" in "\n".join(logged)


def test_fit_roots_within_cap_keeps_all_when_under_cap(monkeypatch):
    # Nothing over the cap: roots pass through untouched and nothing is
    # logged (the common path must stay silent).
    children = {"F10126106": ["F10126107"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 2)
    logged = []

    kept, skipped = fsops.fit_roots_within_cap(children, ["F10126106"],
                                               logged.append)

    assert kept == ["F10126106"]
    assert skipped == []
    assert logged == []


def test_fit_roots_within_cap_drops_only_the_giant(monkeypatch):
    # A diamond root (shared grandchild copied twice = 5) plus two
    # singletons: cap 5 drops only the giant, preserving input order.
    children = {"F10126106": ["F10126107", "F10126108"],
                "F10126107": ["F10126109"],
                "F10126108": ["F10126109"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 5)
    logged = []

    kept, skipped = fsops.fit_roots_within_cap(
        children, ["F10126110", "F10126106", "F10126111"], logged.append)

    assert kept == ["F10126110", "F10126111"]
    assert skipped == [("F10126106", 5)]
    text = "\n".join(logged)
    assert "placement refused for 1 oversized root(s), placing 2 of 3" in text
    assert "skipped oversized root F10126106 (5 copies planned)" in text


def test_fit_roots_within_cap_drops_largest_first_with_stem_tiebreak(
        monkeypatch):
    # Three identical 2-copy roots against a cap of 3: the two smallest
    # stems drop (tie-break), the last one fits.
    children = {"F10126106": ["F10126107"],
                "F10126108": ["F10126109"],
                "F10126110": ["F10126111"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 3)
    logged = []

    kept, skipped = fsops.fit_roots_within_cap(
        children, ["F10126110", "F10126106", "F10126108"], logged.append)

    assert kept == ["F10126110"]
    assert skipped == [("F10126106", 2), ("F10126108", 2)]


def test_fit_roots_within_cap_boundary_and_empty(monkeypatch):
    # Exactly at the cap still places (the check is '>'); an empty root list
    # and a lone over-cap root are handled without raising.
    children = {"F10126106": ["F10126107", "F10126108"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 3)

    kept, skipped = fsops.fit_roots_within_cap(children, ["F10126106"],
                                               lambda msg: None)
    assert (kept, skipped) == (["F10126106"], [])

    kept, skipped = fsops.fit_roots_within_cap(children, [],
                                               lambda msg: None)
    assert (kept, skipped) == ([], [])

    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 2)
    logged = []
    kept, skipped = fsops.fit_roots_within_cap(children, ["F10126106"],
                                               logged.append)
    assert kept == []
    assert skipped == [("F10126106", 3)]
    assert "placing 0 of 1" in "\n".join(logged)



def test_fit_roots_within_cap_counts_adopted_extras(monkeypatch):
    # A small new graph with a large adopted organized subtree: extras ride
    # outside the new-children walk, so the cap must count them or a small
    # accepted graph copies past MAX_PLANNED_COPIES.
    children = {"F10126106": ["F10126107"]}
    monkeypatch.setattr(fsops, "MAX_PLANNED_COPIES", 10)
    logged = []

    kept, skipped = fsops.fit_roots_within_cap(
        children, ["F10126106"], logged.append,
        extra={"F10126106": 8})
    assert (kept, skipped) == (["F10126106"], [])
    assert logged == []

    kept, skipped = fsops.fit_roots_within_cap(
        children, ["F10126106"], logged.append,
        extra={"F10126106": 10})
    assert kept == []
    assert skipped == [("F10126106", 12)]

def test_copy_superseded_failure_warns_and_continues(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    bad_pdf = src / "F10126106.pdf"
    good_pdf = src / "F10126107.pdf"
    bad_pdf.write_text("v1")
    good_pdf.write_text("v2")
    out = tmp_path / "out"
    out.mkdir()
    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        if Path(fsrc.name).name == "F10126106.pdf":
            raise OSError("locked")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []

    n, archived = copy_superseded({"F10126106": bad_pdf, "F10126107": good_pdf},
                                  out, False, logged.append)

    assert n == 1
    # The failed stem is not in the archived set: callers must not retire an
    # _orphans/ copy that the archive never reached.
    assert archived == {"F10126107"}
    assert (out / "_superseded" / "F10126107.pdf").is_file()
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert "WARNING: F10126106: copy failed" in "\n".join(logged)


def test_copy_superseded_atomic_copy_leaves_no_partial_archive(tmp_path, monkeypatch):
    # A killed copy must not leave a truncated final-name PDF: resolve_archive_
    # target would then keep it forever behind a numeric suffix.
    src = tmp_path / "in"
    src.mkdir()
    pdf = src / "F10126106.pdf"
    pdf.write_text("v1")
    out = tmp_path / "out"
    out.mkdir()

    def flaky_copyfileobj(fsrc, fdst, *a, **k):
        fdst.write(b"%PDF-1.7 partial")
        raise OSError("killed")

    monkeypatch.setattr(fsops.shutil, "copyfileobj", flaky_copyfileobj)
    logged = []

    n, archived = copy_superseded({"F10126106": pdf}, out, False, logged.append)

    assert (n, archived) == (0, set())
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert not list((out / "_superseded").glob("*.copy_tmp.*"))
    assert "copy failed" in "\n".join(logged)


def test_copy_watermarked_duplicates_success_and_dry_run(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    pdf1 = src / "F10126106.pdf"
    pdf2 = src / "F10126107.pdf"
    pdf1.write_text("v1")
    pdf2.write_text("v2")
    out = tmp_path / "out"
    out.mkdir()
    logged = []

    n_dry = copy_watermarked_duplicates([pdf1, pdf2], out, dry_run=True, log=logged.append)
    assert n_dry == 2
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert "[DRY-RUN] mkdir+copy F10126106.pdf" in "\n".join(logged)

    logged.clear()
    n_real = copy_watermarked_duplicates([pdf1, pdf2], out, dry_run=False, log=logged.append)
    assert n_real == 2
    assert (out / "_superseded" / "F10126106.pdf").read_text() == "v1"
    assert (out / "_superseded" / "F10126107.pdf").read_text() == "v2"


def test_copy_watermarked_duplicates_dry_run_plans_distinct_suffixes(tmp_path):
    # Same-name sources with different bytes resolve against unchanged disk in
    # dry-run; planned destinations must still show the suffixes a real run
    # would write.
    a_dir = tmp_path / "a"
    b_dir = tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = a_dir / "F10126106.pdf"
    b = b_dir / "F10126106.pdf"
    a.write_text("v1")
    b.write_text("v2")
    out = tmp_path / "out"
    logged = []

    n = copy_watermarked_duplicates([a, b], out, dry_run=True, log=logged.append)

    assert n == 2
    text = "\n".join(logged).replace("\\", "/")
    assert "_superseded/F10126106.pdf" in text
    assert "_superseded/F10126106.1.pdf" in text
    assert not (out / "_superseded").exists()


def test_copy_watermarked_duplicates_dry_run_identical_sources_share_target(tmp_path):
    # PR-FIX-007: same-name sources with identical bytes must plan the same
    # destination (execution reuses the first archive instead of suffixing).
    a_dir = tmp_path / "a"
    b_dir = tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = a_dir / "F10126106.pdf"
    b = b_dir / "F10126106.pdf"
    a.write_text("same")
    b.write_text("same")
    out = tmp_path / "out"
    logged = []

    n = copy_watermarked_duplicates([a, b], out, dry_run=True, log=logged.append)

    assert n == 2
    text = "\n".join(logged).replace("\\", "/")
    assert text.count("_superseded/F10126106.pdf") == 2
    assert "F10126106.1.pdf" not in text

    logged.clear()
    n = copy_watermarked_duplicates([a, b], out, dry_run=False, log=logged.append)

    assert n == 2
    assert (out / "_superseded" / "F10126106.pdf").read_text() == "same"
    assert not (out / "_superseded" / "F10126106.1.pdf").exists()


def test_copy_watermarked_duplicates_never_clobbers_different_content(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    pdf = src / "F10126106.pdf"
    pdf.write_text("v1")
    out = tmp_path / "out"
    target = out / "_superseded" / "F10126106.pdf"
    target.parent.mkdir(parents=True)
    target.write_text("already archived, other copy")
    logged = []

    n = copy_watermarked_duplicates([pdf], out, dry_run=False, log=logged.append)

    assert n == 1
    # Pre-existing archive untouched; the loser archived under a suffix.
    assert target.read_text() == "already archived, other copy"
    assert (out / "_superseded" / "F10126106.1.pdf").read_text() == "v1"

    # Identical bytes reuse the suffixed copy: repeat runs do not grow names.
    logged.clear()
    n = copy_watermarked_duplicates([pdf], out, dry_run=False, log=logged.append)
    assert n == 1
    assert not (out / "_superseded" / "F10126106.2.pdf").exists()


def test_copy_watermarked_duplicates_failure_warns_and_continues(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    bad_pdf = src / "F10126106.pdf"
    good_pdf = src / "F10126107.pdf"
    bad_pdf.write_text("v1")
    good_pdf.write_text("v2")
    out = tmp_path / "out"
    out.mkdir()
    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        if Path(fsrc.name).name == "F10126106.pdf":
            raise OSError("permission denied")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []

    n = copy_watermarked_duplicates([bad_pdf, good_pdf], out, dry_run=False, log=logged.append)

    assert n == 1
    assert (out / "_superseded" / "F10126107.pdf").is_file()
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert "WARNING: F10126106.pdf: copy failed" in "\n".join(logged)


def test_copy_watermarked_atomic_copy_leaves_no_partial_archive(tmp_path,
                                                                monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    pdf = src / "F10126106.pdf"
    pdf.write_text("v1")
    out = tmp_path / "out"
    out.mkdir()

    def flaky_copyfileobj(fsrc, fdst, *a, **k):
        fdst.write(b"%PDF-1.7 partial")
        raise OSError("killed")

    monkeypatch.setattr(fsops.shutil, "copyfileobj", flaky_copyfileobj)
    logged = []

    n = copy_watermarked_duplicates([pdf], out, dry_run=False, log=logged.append)

    assert n == 0
    assert not (out / "_superseded" / "F10126106.pdf").exists()
    assert not list((out / "_superseded").glob("*.copy_tmp.*"))
    assert "copy failed" in "\n".join(logged)


def test_copy_watermarked_duplicates_symlink_refused(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    real_pdf = src / "F10126106.pdf"
    real_pdf.write_text("v1")
    link_pdf = src / "F10126107.pdf"
    try:
        link_pdf.symlink_to(real_pdf)
    except (OSError, NotImplementedError):
        return
    out = tmp_path / "out"
    out.mkdir()
    logged = []

    n = copy_watermarked_duplicates([link_pdf], out, dry_run=False, log=logged.append)

    assert n == 0
    assert not (out / "_superseded" / "F10126107.pdf").exists()
    assert "WARNING: F10126107.pdf: copy skipped (symlink refused)" in "\n".join(logged)


def test_copy_orphans_failure_warns_and_continues(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    bad_pdf = src / "F10126106.pdf"
    good_pdf = src / "F10126107.pdf"
    bad_pdf.write_text("v1")
    good_pdf.write_text("v2")
    out = tmp_path / "out"
    out.mkdir()
    real_copyfileobj = fsops.shutil.copyfileobj

    def fake_copyfileobj(fsrc, fdst, *a, **k):
        if Path(fsrc.name).name == "F10126106.pdf":
            raise OSError("permission denied")
        return real_copyfileobj(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", fake_copyfileobj)
    logged = []
    index = {"F10126106": bad_pdf, "F10126107": good_pdf}
    parked = set()
    n = copy_orphans(["F10126106", "F10126107"], index, out, False,
                     logged.append, parked_out=parked)

    assert n == 1
    # Only the copy that landed counts as parked: a caller that subtracts
    # every orphan from its unplaced report would hide the failed one.
    assert parked == {"F10126107"}
    assert (out / "_orphans" / "F10126107.pdf").is_file()
    assert not (out / "_orphans" / "F10126106.pdf").exists()
    text = "\n".join(logged)
    assert "WARNING: F10126106: copy failed" in text
    assert "Stored 1 orphan(s) in _orphans/" in text


def test_canonical_stem_real_world_names():
    assert canonical_stem("F10187622_B_DWG1") == "F10187622_B_DWG1"
    assert canonical_stem("F10187622-B-CHK") == "F10187622_B_CHK"
    assert canonical_stem("F10052259---DWG1") == "F10052259___DWG1"
    assert canonical_stem("2.20.3.9 F10196150--CHK") == "F10196150__CHK"
    assert canonical_stem("2.20.3.18.F10196578-A-CHK") == "F10196578_A_CHK"
    assert canonical_stem("F10137913 KIT, MAGNETIC SHIELD COUPLER") == "F10137913"
    assert canonical_stem("F10194480-PID HB650 CM Kit Deliverables") == "F10194480_PID"
    assert canonical_stem("FC0107818___DWG1") == "FC0107818___DWG1"
    assert canonical_stem("f10126106_b_dwg1") == "F10126106_B_DWG1"
    assert canonical_stem("Annexure A-II") is None
    assert canonical_stem("19-99140_Manual") is None
    assert canonical_stem("") is None


def test_build_pdf_index_accepts_hyphen_prefixed_and_titled_names(tmp_path):
    for rel in ("F10126106---CHK.pdf", "F10126107-A-DWG1.pdf",
                "2.20.3.9 F10126108--CHK.pdf",
                "F10126109 KIT, MAGNETIC SHIELD COUPLER.pdf",
                "Annexure A-II.pdf"):
        (tmp_path / rel).write_bytes(b"%PDF")

    lines = []
    index, duplicates = build_pdf_index(tmp_path, lines.append)

    assert sorted(index) == ["F10126106___CHK", "F10126107_A_DWG1",
                             "F10126108__CHK", "F10126109"]
    assert duplicates == {}
    assert lines == [
        "Ignored 1 PDF(s) with non-part filenames:",
        "  Annexure A-II.pdf",
    ]


def test_build_pdf_index_hyphen_and_underscore_copies_share_stem(tmp_path):
    hyphen = tmp_path / "F10126106-A-DWG1.pdf"
    underscore = tmp_path / "F10126106_A_DWG1.pdf"
    hyphen.write_bytes(b"hyphen")
    underscore.write_bytes(b"underscore")

    index, duplicates = build_pdf_index(tmp_path)

    assert list(index) == ["F10126106_A_DWG1"]
    assert index["F10126106_A_DWG1"] == hyphen
    assert duplicates["F10126106_A_DWG1"] == [underscore]


def test_find_organized_pdfs_canonicalizes_hyphen_names(tmp_path):
    tree_dir = tmp_path / "F10126106 Assembly"
    tree_dir.mkdir()
    pdf = tree_dir / "F10126106-A-DWG1.pdf"
    pdf.write_bytes(b"%PDF")

    organized = find_organized_pdfs(tmp_path)

    assert list(organized) == ["F10126106_A_DWG1"]
    assert organized["F10126106_A_DWG1"] == [pdf]


def test_retire_adopted_orphans_includes_superseded_stems(tmp_path):
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    sup_orph = orphans_dir / "F10126107.pdf"
    unrelated_orph = orphans_dir / "F10126108.pdf"
    sup_orph.write_bytes(b"old rev")
    unrelated_orph.write_bytes(b"parked")

    # Empty default keeps old behavior: superseded-only orphan stays.
    logged = []
    n = retire_adopted_orphans({"F10126107": sup_orph, "F10126108": unrelated_orph},
                               out, False, logged.append)
    assert n == 0
    assert sup_orph.is_file()
    assert unrelated_orph.is_file()

    # Superseded stem with no copy of its bytes anywhere: the parked copy may
    # be the only holder, so it stays (with a warning) even when superseded.
    logged = []
    n = retire_adopted_orphans({"F10126107": sup_orph, "F10126108": unrelated_orph},
                               out, False, logged.append,
                               superseded={"F10126107"})
    assert n == 0
    assert sup_orph.is_file()
    assert unrelated_orph.is_file()

    # Superseded stem whose bytes do survive in the archive: retired.
    sup_dir = out / "_superseded"
    sup_dir.mkdir(parents=True)
    (sup_dir / "F10126107.pdf").write_bytes(b"old rev")
    n = retire_adopted_orphans({"F10126107": sup_orph}, out, False,
                               lambda msg: None, superseded={"F10126107"})
    assert n == 1
    assert not sup_orph.exists()


def test_retire_adopted_orphans_planned_covers_dry_run_placement(tmp_path):
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    orphans_dir.mkdir(parents=True)
    orph = orphans_dir / "F10126108.pdf"
    orph.write_bytes(b"parked")

    # Old behavior (default): nothing live on disk, dry-run stays silent.
    logged = []
    n = retire_adopted_orphans({"F10126108": orph}, out, True, logged.append)
    assert n == 0
    assert orph.is_file()
    assert "retire orphan copy" not in "\n".join(logged)

    # Planned (adopted by this run's placement, not yet copied in dry-run):
    # dry-run reports it without touching disk.
    logged = []
    n = retire_adopted_orphans({"F10126108": orph}, out, True, logged.append,
                               planned={"F10126108"})
    assert n == 0
    assert orph.is_file()
    text = "\n".join(logged)
    assert "[DRY-RUN] retire orphan copy:" in text
    assert "F10126108" in text


def test_retire_adopted_orphans_superseded_requires_matching_archive(tmp_path):
    # A superseded stem only retires the parked copy when the parked bytes
    # survive somewhere: an archive holding the NEW input bytes leaves the
    # parked copy as the only holder of the old ones, so it must be kept.
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    sup_dir = out / "_superseded"
    orphans_dir.mkdir(parents=True)
    sup_dir.mkdir(parents=True)
    orphan = orphans_dir / "F10126107.pdf"
    orphan.write_bytes(b"old input bytes")
    (sup_dir / "F10126107.pdf").write_bytes(b"newer input bytes")
    logged = []

    retired = retire_adopted_orphans({"F10126107": orphan}, out, False,
                                     logged.append, superseded={"F10126107"})

    assert retired == 0
    assert orphan.is_file()
    assert "not retired: no byte-identical copy in tree or _superseded/; kept" \
        in "\n".join(logged)


def test_retire_adopted_orphans_superseded_retires_on_matching_archive(tmp_path):
    # The safe supersede case: the archived copy holds exactly the parked
    # bytes, so nothing is lost by retiring the parked duplicate.
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    sup_dir = out / "_superseded"
    orphans_dir.mkdir(parents=True)
    sup_dir.mkdir(parents=True)
    orphan = orphans_dir / "F10126107.pdf"
    orphan.write_bytes(b"same bytes")
    (sup_dir / "F10126107.pdf").write_bytes(b"same bytes")
    logged = []

    retired = retire_adopted_orphans({"F10126107": orphan}, out, False,
                                      logged.append, superseded={"F10126107"})

    assert retired == 1
    assert not orphan.exists()
    assert "Retired 1 orphan copy(ies)" in "\n".join(logged)


def test_retire_adopted_orphans_keeps_differing_live_copy(tmp_path):
    # A same-stem live copy with different bytes must not retire the parked
    # copy: it may be the only copy of those bytes (input updated later).
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    live_dir = out / "F10126109 Parent" / "F10126108 Child"
    orphans_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)
    orphan = orphans_dir / "F10126108.pdf"
    orphan.write_bytes(b"newer input bytes")
    (live_dir / "F10126108.pdf").write_bytes(b"older placed bytes")
    logged = []

    retired = retire_adopted_orphans({"F10126108": orphan}, out, False,
                                     logged.append)

    assert retired == 0
    assert orphan.is_file()
    assert "not retired: no byte-identical regular live copy; kept" in "\n".join(logged)


def test_retire_adopted_orphans_symlinked_live_copy_kept(tmp_path):
    # A symlinked live entry is not a managed copy: even when its target has
    # identical bytes, the parked orphan stays.
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    live_dir = out / "F10126109 Parent" / "F10126108 Child"
    orphans_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)
    payload = b"%PDF-1.4 identical bytes"
    orphan = orphans_dir / "F10126108.pdf"
    orphan.write_bytes(payload)
    referent = tmp_path / "external.pdf"
    referent.write_bytes(payload)
    link = live_dir / "F10126108.pdf"
    try:
        link.symlink_to(referent)
    except OSError:
        pytest.skip("symlink creation not permitted")
    logged = []

    retired = retire_adopted_orphans({"F10126108": orphan}, out, False,
                                     logged.append)

    assert retired == 0
    assert orphan.is_file()
    assert "not retired: no byte-identical regular live copy" in "\n".join(logged)


def test_retire_adopted_orphans_identical_live_copy_retires(tmp_path):
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    live_dir = out / "F10126109 Parent" / "F10126108 Child"
    orphans_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)
    payload = b"%PDF-1.4 identical bytes"
    orphan = orphans_dir / "F10126108.pdf"
    orphan.write_bytes(payload)
    (live_dir / "F10126108.pdf").write_bytes(payload)
    logged = []

    retired = retire_adopted_orphans({"F10126108": orphan}, out, False,
                                     logged.append)

    assert retired == 1
    assert not orphan.exists()


def test_sweep_supersede_staging_ignores_lookalikes(tmp_path):
    # Only the exact `<name>.pdf.supersede_tmp.<pid>` shape is swept; anything
    # else that happens to contain the marker is not ours to delete. `\d` would
    # match Unicode digits (a user file named with them) - the pid is ASCII.
    folder = tmp_path / "F10126106 Assembly"
    folder.mkdir()
    not_pdf = folder / "notes.supersede_tmp.123"
    bad_pid = folder / "F10126107.pdf.supersede_tmp.abc"
    upper = folder / "F10126107.PDF.supersede_tmp.7"
    unicode_pid = folder / "F10126108.pdf.supersede_tmp.\u0663"
    for p in (not_pdf, bad_pid, upper, unicode_pid):
        p.write_bytes(b"partial")
    logged = []

    sweep_supersede_staging(tmp_path, False, logged.append)

    assert not_pdf.is_file()
    assert bad_pid.is_file()
    assert unicode_pid.is_file()
    assert not upper.exists()
    assert sum("removed leftover supersede staging" in m for m in logged) == 1


def test_place_files_iterative_below_default_recursion_limit(tmp_path, monkeypatch):
    # Regression for the iterative rewrite: 600-deep chain, recursion limit
    # far below the traversal depth (the recursive version raised here).
    # Path limits are lifted so the traversal actually reaches the depth cap.
    import sys

    from fermi_organizer.config import TREE_MAX_DEPTH

    monkeypatch.setattr(fsops, "MAX_PATH", 10 ** 9)
    monkeypatch.setattr(fsops, "MAX_DIR", 10 ** 9)
    chain = {f"F{10126000 + i}": [f"F{10126001 + i}"] for i in range(600)}
    chain["F10126599"] = []
    index = {stem: tmp_path / (stem + ".pdf") for stem in chain}
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(300)
    try:
        total = place_files(chain, ["F10126000"], index, tmp_path / "out",
                            True, lambda msg: None)
    finally:
        sys.setrecursionlimit(limit)
    assert total == TREE_MAX_DEPTH + 1


def test_place_files_linked_guard_walks_each_folder_once(tmp_path, monkeypatch):
    # Re-walking the whole ancestor chain for every folder made a deep plan
    # quadratic in realpath calls: a 500-deep dry run outlived the Windows CI
    # job timeout. The traversal is top-down, so one probe per folder answers
    # the same question for its subtree.
    depth = 40
    chain = {f"F{10126000 + i}": [f"F{10126001 + i}"] for i in range(depth)}
    chain[f"F{10126000 + depth}"] = []
    index = {stem: tmp_path / (stem + ".pdf") for stem in chain}
    monkeypatch.setattr(fsops, "MAX_PATH", 10 ** 9)
    monkeypatch.setattr(fsops, "MAX_DIR", 10 ** 9)
    probed = []

    def probe(path):
        probed.append(path)
        return False

    monkeypatch.setattr(fsops, "_is_dir_link", probe)

    total = place_files(chain, ["F10126000"], index, tmp_path / "out",
                        True, lambda msg: None)

    assert total == depth + 1
    # One probe per folder; the old full walk probed sum(1..depth+1) of them.
    assert len(probed) <= depth + 1


def test_place_files_cyclic_children_bounded_no_recursion_error(tmp_path, monkeypatch):
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")
    logged = []
    # Lift the path guards: with them in place a self-cycle stops at whichever
    # depth first exceeds MAX_PATH, which depends on the tmpdir length. The
    # bound under test is the depth cap, so it has to be what fires.
    monkeypatch.setattr(fsops, "MAX_DIR", 10 ** 9)
    monkeypatch.setattr(fsops, "MAX_PATH", 10 ** 9)

    total = place_files({"F10126106": ["F10126106"]}, ["F10126106"],
                        {"F10126106": pdf}, folder, True, logged.append)

    assert total == fsops.TREE_MAX_DEPTH + 1
    assert any("truncated at depth" in line for line in logged)


def test_place_files_accepts_a_one_shot_iterator_of_roots(tmp_path):
    # place_files reads `roots` twice: the fan-out preflight, then the
    # traversal. A generator consumed by the preflight would leave the
    # traversal empty, so the call would copy nothing and report zero.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")
    logged = []

    total = place_files({"F10126106": []}, iter(["F10126106"]),
                        {"F10126106": pdf}, folder, False, logged.append)

    assert total == 1
    assert (folder / "F10126106" / "F10126106.pdf").is_file()


def test_place_files_reports_only_roots_that_placed_something(tmp_path, monkeypatch):
    # A root whose whole subtree is refused has no file in the tree, so it
    # must not be reported as placed (its PDFs belong in the unplaced list).
    folder = tmp_path / "out"
    pdfs = {}
    for stem in ("F10126106", "F10126107"):
        pdfs[stem] = tmp_path / f"{stem}.pdf"
        pdfs[stem].write_bytes(b"%PDF")
    placed = []
    failed = set()
    monkeypatch.setattr(fsops, "_is_dir_link",
                        lambda path: path.name == "F10126106")

    total = place_files({"F10126106": [], "F10126107": []},
                        ["F10126106", "F10126107"], pdfs, folder, False,
                        lambda m: None, placed_out=placed, failed_out=failed)

    assert total == 1
    assert placed == ["F10126107"]
    # The refused subtree is reported per file too: its copy is never attempted,
    # so nothing else would surface it in the unplaced list.
    assert failed == {"F10126106"}


def test_place_files_reports_a_file_it_could_not_copy(tmp_path, monkeypatch):
    # A root that placed most of its subtree must still hand back the one file
    # that failed: per-root reporting would mark the whole subtree placed.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")

    def boom(src, dst, root):
        raise OSError("disk full")

    monkeypatch.setattr(fsops, "_copy_atomic", boom)
    failed = set()
    total = place_files({"F10126106": []}, ["F10126106"],
                        {"F10126106": pdf}, folder, False,
                        lambda m: None, failed_out=failed)

    assert total == 0
    assert failed == {"F10126106"}


def test_place_files_dry_run_refuses_a_linked_ancestor(tmp_path, monkeypatch):
    # The guard only stats the path, so a dry run can run it. Before that it
    # was in the execute branch alone: the plan reported the root as placed
    # and its PDFs never appeared under Unplaced, although a real run refuses
    # the whole subtree.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")
    monkeypatch.setattr(fsops, "_is_dir_link",
                        lambda path: path.name == "F10126106")
    placed, failed = [], set()

    total = place_files({"F10126106": []}, ["F10126106"],
                        {"F10126106": pdf}, folder, True,
                        lambda m: None, placed_out=placed, failed_out=failed)

    assert total == 0
    assert placed == []
    assert failed == {"F10126106"}


def test_place_files_does_not_report_a_shared_file_copied_under_another_parent(
        tmp_path, monkeypatch):
    # A claimed child is copied into every claimant's subtree. One failed
    # attempt must not put the stem back after reachability marked it placed:
    # the tree holds a copy, so the Unplaced report would name a file that is
    # there. The failed root has to carry a real child for this to bite -
    # with an empty children map the shared copy never runs.
    folder = tmp_path / "out"
    pdfs = {}
    for stem in ("F10126106", "F10126107", "F10126108"):
        pdfs[stem] = tmp_path / f"{stem}.pdf"
        pdfs[stem].write_bytes(b"%PDF")
    real_copy = fsops._copy_atomic

    def flaky(src, dst, root):
        if Path(dst).name == "F10126108.pdf" and "F10126106" in str(dst):
            raise OSError("disk full")
        return real_copy(src, dst, root)

    monkeypatch.setattr(fsops, "_copy_atomic", flaky)
    failed = set()
    total = place_files({"F10126106": ["F10126108"],
                         "F10126107": ["F10126108"]},
                        ["F10126106", "F10126107"], pdfs, folder, False,
                        lambda m: None, failed_out=failed)

    assert total == 3
    assert failed == set()


def test_retire_adopted_orphans_unlink_failure_logs_warning_and_continues(tmp_path, monkeypatch):
    out = tmp_path / "out"
    orphans_dir = out / "_orphans"
    sup_dir = out / "_superseded"
    orphans_dir.mkdir(parents=True)
    sup_dir.mkdir(parents=True)
    orph1 = orphans_dir / "F10126107.pdf"
    orph2 = orphans_dir / "F10126108.pdf"
    orph1.write_bytes(b"orph1")
    orph2.write_bytes(b"orph2")
    # Both stems are superseded: retirement is only due because the parked
    # bytes survive in the archive.
    (sup_dir / "F10126107.pdf").write_bytes(b"orph1")
    (sup_dir / "F10126108.pdf").write_bytes(b"orph2")

    real_unlink = Path.unlink

    def fake_unlink(self, *args, **kwargs):
        if "F10126107" in self.name:
            raise OSError("Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    logged = []

    retired = retire_adopted_orphans(
        {"F10126107": orph1, "F10126108": orph2},
        out,
        dry_run=False,
        log=logged.append,
        superseded={"F10126107", "F10126108"},
    )

    assert retired == 1
    assert orph1.is_file()
    assert not orph2.exists()
    log_text = "\n".join(logged)
    assert "WARNING: could not retire orphan copy F10126107: Permission denied" in log_text
    assert "Retired 1 orphan copy(ies) from _orphans/ (adopted into tree)" in log_text


def test_sweep_supersede_staging_dry_run_reports_real_run_removes(tmp_path):
    (tmp_path / "F10126106 Assembly").mkdir()
    stale = tmp_path / "F10126106 Assembly" / "F10126107.pdf.supersede_tmp.12345"
    stale.write_bytes(b"partial")
    (tmp_path / "_superseded").mkdir()
    nested = tmp_path / "_superseded" / "F10126106.pdf.supersede_tmp.99999"
    nested.write_bytes(b"partial")
    logged = []

    sweep_supersede_staging(tmp_path, True, logged.append)
    assert stale.is_file() and nested.is_file()
    assert sum("[DRY-RUN]" in m for m in logged) == 1

    logged.clear()
    sweep_supersede_staging(tmp_path, False, logged.append)
    assert not stale.exists()
    # System dirs are never swept: staging only happens in the tree, so a
    # matching name under _superseded/ is not ours to delete.
    assert nested.is_file()
    assert sum("removed leftover supersede staging" in m for m in logged) == 1
    # PDFs are never touched.
    pdf = tmp_path / "F10126106 Assembly" / "F10126106.pdf"
    pdf.write_bytes(b"drawing")
    sweep_supersede_staging(tmp_path, False, logged.append)
    assert pdf.is_file()


def test_sweep_supersede_staging_missing_output_is_noop(tmp_path):
    logged = []
    sweep_supersede_staging(tmp_path / "nope", False, logged.append)
    assert logged == []


def test_sweep_removes_copy_tmp_staging(tmp_path):
    d = tmp_path / "F10126106 Assembly"
    d.mkdir()
    leftover = d / "F10126107.pdf.copy_tmp.12345"
    leftover.write_bytes(b"partial")
    lookalike = d / "F10126107.pdf.copy_tmp.notdigits"
    lookalike.write_bytes(b"x")
    logged = []

    sweep_supersede_staging(tmp_path, False, logged.append)

    assert not leftover.exists()
    assert lookalike.is_file()


def test_sweep_copy_tmp_in_system_dirs(tmp_path):
    # _copy_atomic stages orphan copies inside _orphans/, so copy_tmp
    # leftovers are swept there too; supersede staging under a system dir is
    # still left alone (it only ever happens in the tree).
    orphans = tmp_path / "_orphans"
    orphans.mkdir()
    orphan_tmp = orphans / "F10126107.pdf.copy_tmp.12345"
    orphan_tmp.write_bytes(b"partial")
    sup = tmp_path / "_superseded"
    sup.mkdir()
    sup_tmp = sup / "F10126106.pdf.supersede_tmp.99999"
    sup_tmp.write_bytes(b"partial")
    logged = []

    sweep_supersede_staging(tmp_path, False, logged.append)

    assert not orphan_tmp.exists()
    assert sup_tmp.is_file()


def test_place_files_failed_copy_leaves_no_partial_target(tmp_path, monkeypatch):
    # A failure mid-write must not leave a truncated PDF at the target:
    # later runs treat any tree PDF as placed and would never retry it.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF-real-bytes")
    calls = {"n": 0}
    real = fsops.shutil.copyfileobj

    def flaky(fsrc, fdst, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            fdst.write(b"partial")
            raise OSError("disk full")
        return real(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", flaky)
    target = folder / "F10126106" / "F10126106.pdf"

    place_files({}, ["F10126106"], {"F10126106": pdf}, folder, False,
                lambda m: None)
    assert not target.exists()
    assert not [p for p in folder.rglob("*") if "copy_tmp" in p.name]

    # The next run retries and completes.
    place_files({}, ["F10126106"], {"F10126106": pdf}, folder, False,
                lambda m: None)
    assert target.read_bytes() == b"%PDF-real-bytes"


def test_copy_atomic_refuses_symlinked_staging(tmp_path):
    # The staging name is PID-predictable and copy2 follows a symlink on
    # write: a link planted at the staging path must not redirect the copy
    # outside the tree.
    out = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF-real")
    target = out / "F10126106" / "F10126106.pdf"
    target.parent.mkdir(parents=True)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"untouched")
    staging = target.with_name(f"{target.name}.copy_tmp.{os.getpid()}")
    try:
        os.symlink(str(victim), str(staging))
    except OSError:
        pytest.skip("symlink creation not permitted")

    n = place_files({}, ["F10126106"], {"F10126106": pdf}, out, False,
                    lambda m: None)

    assert n == 0
    assert victim.read_bytes() == b"untouched"
    assert not target.exists()


def test_copy_atomic_replaces_stale_staging_leftover(tmp_path):
    # A crashed run can leave a regular staging file behind: it is replaced
    # (O_EXCL alone would block the copy forever).
    out = tmp_path / "out"
    target = out / "F10126106" / "F10126106.pdf"
    target.parent.mkdir(parents=True)
    staging = target.with_name(f"{target.name}.copy_tmp.{os.getpid()}")
    staging.write_bytes(b"crashed leftover")
    src = tmp_path / "src.pdf"
    src.write_bytes(b"%PDF-real")

    fsops._copy_atomic(src, target)

    assert target.read_bytes() == b"%PDF-real"
    assert not staging.exists()


def test_staged_copy_rechecks_symlink_after_open(tmp_path, monkeypatch):
    # Windows follows a dangling link even with O_EXCL: a link swapped in
    # between the pre-check and the open must be caught by the post-open
    # re-check, with nothing written through it.
    src = tmp_path / "src.pdf"
    src.write_bytes(b"data")
    staging = tmp_path / "x.pdf.copy_tmp.1"
    state = {"n": 0}

    def fake_islink(p):
        state["n"] += 1
        return state["n"] > 1  # planted only for the re-check

    monkeypatch.setattr(fsops, "_islink", fake_islink)

    with pytest.raises(OSError, match="became a symlink"):
        fsops._staged_copy(src, staging)

    assert not staging.exists()


def test_copy_orphans_failed_copy_leaves_no_partial(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF-real")
    calls = {"n": 0}
    real = fsops.shutil.copyfileobj

    def flaky(fsrc, fdst, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            fdst.write(b"partial")
            raise OSError("boom")
        return real(fsrc, fdst, *a, **k)

    monkeypatch.setattr(fsops.shutil, "copyfileobj", flaky)
    target = out / "_orphans" / "F10126106.pdf"

    n1 = copy_orphans(["F10126106"], {"F10126106": pdf}, out, False,
                      lambda m: None)
    assert n1 == 0
    assert not target.exists()

    n2 = copy_orphans(["F10126106"], {"F10126106": pdf}, out, False,
                      lambda m: None)
    assert n2 == 1
    assert target.read_bytes() == b"%PDF-real"


@pytest.mark.skipif(os.name != "nt", reason="Windows MAX_PATH semantics")
def test_copy_ops_read_sources_beyond_max_path(tmp_path):
    # LongPathsEnabled=0: open() on an absolute path >= 260 chars fails with
    # ENOENT even though the file exists (real HBCM run: 6 CHK archive copies
    # failed). _native() adds the \\?\ prefix so input-derived copies work.
    seg = "s" * 40
    src_dir = tmp_path
    while len(str(src_dir / "F10126106.pdf")) < 300:
        src_dir = src_dir / seg
    Path("\\\\?\\" + str(src_dir)).mkdir(parents=True)
    src = src_dir / "F10126106.pdf"
    Path("\\\\?\\" + str(src)).write_bytes(b"deep payload")
    assert len(str(src)) >= 260

    out = tmp_path / "out"
    logged = []
    n, archived = copy_superseded({"F10126106": src}, out, False, logged.append)
    assert (n, archived) == (1, {"F10126106"})
    assert (out / "_superseded" / "F10126106.pdf").read_bytes() == b"deep payload"

    tree = tmp_path / "tree"
    assert place_files({"F10126106": []}, ["F10126106"],
                       {"F10126106": src}, tree, False, logged.append) == 1
    assert (tree / "F10126106" / "F10126106.pdf").read_bytes() == b"deep payload"
    assert not any("copy failed" in m for m in logged)
    # _exists sees beyond MAX_PATH; plain Path.exists() returns False there.
    assert fsops._exists(src)
    assert not fsops._exists(src_dir / "F10199999.pdf")
    # Remove the long chain ourselves - plain rmtree cannot reach it.
    import shutil
    shutil.rmtree("\\\\?\\" + str(tmp_path), ignore_errors=True)

def test_native_long_unc_paths_get_unc_prefix():
    if os.name != "nt":
        pytest.skip("Windows path semantics")
    long_unc = "\\\\server\\share\\folder\\" + "s" * 300 + "\\F10126106.pdf"
    out = fsops._native(long_unc)
    assert out == "\\\\?\\UNC\\" + long_unc[2:]


def test_copy_watermarked_refuses_long_destination_symlink(tmp_path):
    # A destination symlink past MAX_PATH makes Path.is_symlink() go blind
    # (lstat ENOENT -> False); the prefixed copy2 would then follow the link
    # and overwrite its referent.
    if os.name != "nt":
        pytest.skip("Windows path semantics")
    import shutil

    seg = "w" * 40
    out = tmp_path
    while len(str(out / "_superseded" / "F10126106.pdf")) < 300:
        out = out / seg
    Path("\\\\?\\" + str(out)).mkdir(parents=True)
    sf = out / "_superseded"
    Path("\\\\?\\" + str(sf)).mkdir()
    referent = tmp_path / "referent.txt"
    referent.write_bytes(b"REFERENT")
    link = sf / "F10126106.pdf"
    try:
        os.symlink(str(referent), "\\\\?\\" + str(link))
    except OSError:
        # Clean up here: pytest's tmp cleanup cannot reach >= 260-char paths.
        shutil.rmtree("\\\\?\\" + str(tmp_path), ignore_errors=True)
        pytest.skip("symlink creation not permitted at long paths")
    src = tmp_path / "F10126106.pdf"
    src.write_bytes(b"new content")
    logged = []

    n = copy_watermarked_duplicates([src], out, False, logged.append)

    assert n == 0
    assert referent.read_bytes() == b"REFERENT"
    assert any("symlink refused" in m for m in logged)
    shutil.rmtree("\\\\?\\" + str(tmp_path), ignore_errors=True)


def test_symlink_guard_checks_through_native_prefix(tmp_path, monkeypatch):
    # Path.is_symlink() goes blind past MAX_PATH (lstat ENOENT -> False), so
    # the copy guards must consult os.path.islink(_native(...)) - otherwise a
    # long destination symlink is followed by the prefixed copy2 and its
    # referent overwritten. The spy also pins the wiring on platforms where
    # creating real symlinks needs privilege we may not hold.
    recorded = []
    real_islink = os.path.islink

    def spy(p):
        recorded.append(p)
        return real_islink(p)

    monkeypatch.setattr(os.path, "islink", spy)
    src = tmp_path / "F10126106.pdf"
    src.write_bytes(b"x")
    (tmp_path / "_superseded").mkdir()
    logged = []

    n = copy_watermarked_duplicates([src], tmp_path, False, logged.append)

    assert n == 1  # no real link here; the copy proceeds
    # The archive-directory guard runs first (a junction at _superseded/ must
    # be refused before any existing copy is trusted); the per-file guard then
    # consults the source and the destination. shutil.copy2/copystat may add
    # its own islink(dst) look on top.
    assert fsops._native(tmp_path / "_superseded") in recorded
    assert fsops._native(src) in recorded
    assert fsops._native(tmp_path / "_superseded" / "F10126106.pdf") in recorded


def test_strip_ext_prefix_round_trips_both_forms():
    # _native prefixes only the side of a comparison that crosses 260 chars, so
    # the link check strips it from both: an unprefixed pair reported the first
    # long directory in a tree as a link and pruned its PDFs.
    assert treescan.strip_ext_prefix(r"\\?\C:\tree\a") == r"C:\tree\a"
    assert treescan.strip_ext_prefix(r"\\?\UNC\srv\share\a") == r"\\srv\share\a"
    assert treescan.strip_ext_prefix(r"C:\tree\a") == r"C:\tree\a"
    assert treescan.strip_ext_prefix(r"\\srv\share\a") == r"\\srv\share\a"


def test_is_dir_link_is_false_for_a_plain_directory(tmp_path):
    plain = tmp_path / "plain"
    (plain / "nested").mkdir(parents=True)
    assert fsops._is_dir_link(plain) is False
    assert fsops._is_dir_link(plain / "nested") is False


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_place_files_refuses_a_junction_at_the_planned_folder(tmp_path, make_pdf):
    # A junction sitting at a planned folder path redirects every copy for that
    # subtree outside the output tree while the run reports success. The write
    # must be refused and no byte may land outside.
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "out"
    root.mkdir()
    link = root / "1.1.2.0 WIDGET"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")

    src = tmp_path / "F10126106.pdf"
    make_pdf(src, ["NAME", "WIDGET"])
    index = {"F10126106": src}
    logged = []
    try:
        place_files({"F10126106": set()}, ["F10126106"], index, root, False,
                    logged.append, folder_names={"F10126106": "1.1.2.0 WIDGET"})
        assert list(outside.iterdir()) == []
        assert any("linked/junction ancestor" in m for m in logged)
    finally:
        os.rmdir(link)


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_copy_superseded_refuses_a_junction_at_the_archive_dir(tmp_path, make_pdf):
    # Same guard for the archive paths: a junction at _superseded/ must not let
    # the archive copy write outside the tree.
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "out"
    root.mkdir()
    link = root / "_superseded"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")

    src = tmp_path / "F10126106.pdf"
    make_pdf(src, ["NAME", "WIDGET"])
    logged = []
    try:
        n, archived = copy_superseded({"F10126106": src}, root, False, logged.append)
        assert n == 0
        assert archived == set()
        assert list(outside.iterdir()) == []
        assert any("linked/junction ancestor" in m for m in logged)
    finally:
        os.rmdir(link)


def test_folder_moves_resolve_matches_the_linear_scan():
    # The indexed resolver must agree with the original one-pass scan on any
    # chronological move list, including a path reused as a later destination.
    import random

    rnd = random.Random(1234)
    base = Path("output")
    folders = [base / f"F{i}" for i in range(6)] + [base / "F0" / "inner"]
    for _ in range(300):
        moves = fsops.FolderMoves()
        plain = {}
        for _ in range(rnd.randint(0, 8)):
            old = rnd.choice(folders)
            new = base / f"N{rnd.randint(0, 5)}"
            moves[old] = new
            plain[old] = new
        for folder in folders:
            expected = folder
            for old, new in plain.items():
                if expected == old or expected.is_relative_to(old):
                    expected = new.joinpath(*expected.relative_to(old).parts)
            assert moves.resolve(folder) == expected, (list(plain.items()), folder)


def test_folder_moves_resolve_is_not_quadratic(monkeypatch):
    # Repair on an off-plan tree was O(folders x moves): 1.18 s / 4.14 s /
    # 15.32 s at 250 / 500 / 1,000 folders. Count the ancestor tests instead
    # of timing, so the guard cannot flake on a slow runner.
    calls = 0
    real = Path.is_relative_to

    def counting(self, other):
        nonlocal calls
        calls += 1
        return real(self, other)

    monkeypatch.setattr(Path, "is_relative_to", counting)
    moves = fsops.FolderMoves()
    base = Path("output")
    for i in range(1000):
        moves[base / f"F{i}"] = base / f"N{i}"
    for i in range(1000):
        moves.resolve(base / f"F{i}")
    assert calls < 100_000, f"resolution looks quadratic again: {calls} ancestor tests"


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_place_files_does_not_mkdir_through_a_junction(tmp_path, make_pdf):
    # The guard must run before mkdir(parents=True): a junction at an ANCESTOR
    # of the planned folder otherwise has mkdir create the descendant directory
    # outside the tree, even though the copy itself is refused afterwards.
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "out"
    root.mkdir()
    link = root / "link"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")

    parent = tmp_path / "F10126106.pdf"
    child = tmp_path / "F10126107.pdf"
    make_pdf(parent, ["NAME", "PARENT"])
    make_pdf(child, ["NAME", "CHILD"])
    index = {"F10126106": parent, "F10126107": child}
    logged = []
    try:
        place_files({"F10126106": {"F10126107"}, "F10126107": set()},
                    ["F10126106"], index, root, False, logged.append,
                    folder_names={"F10126106": "link", "F10126107": "child"})
        assert not (outside / "child").exists(), "mkdir escaped the output tree"
        assert list(outside.iterdir()) == []
        assert any("junction ancestor" in m for m in logged)
    finally:
        os.rmdir(link)


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_place_copy_does_not_mkdir_through_a_junction(tmp_path, make_pdf):
    # Repair's second-claimant copy created the target folder before the
    # linked-ancestor check inside _copy_atomic, so mkdir(parents=True) could
    # create the planned folder outside the tree.
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "out"
    (root / "A").mkdir(parents=True)
    link = root / "link"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")

    src = root / "A" / "F10126106.pdf"
    make_pdf(src, ["NAME", "WIDGET"])
    organized = {"F10126106": [src]}
    logged = []
    try:
        assert fsops._place_copy("F10126106", organized, link / "new", root,
                                 False, logged.append, None) is False
        assert not (outside / "new").exists(), "mkdir escaped the output tree"
        assert any("junction ancestor" in m for m in logged)
    finally:
        os.rmdir(link)


def test_copystat_failure_leaves_no_staging_file(tmp_path, monkeypatch):
    # _staged_copy wrote the bytes, then copied metadata outside its cleanup
    # block: a copystat failure escaped with the staging file on disk, and
    # _copy_atomic (created=False) skipped its unlink.
    import shutil as _shutil

    def boom(*a, **k):
        raise OSError("metadata copy failed")

    monkeypatch.setattr(_shutil, "copystat", boom)
    src = tmp_path / "F10126106.pdf"
    src.write_bytes(b"bytes")
    dst = tmp_path / "out" / "F10126106.pdf"
    dst.parent.mkdir()

    with pytest.raises(OSError):
        fsops._copy_atomic(src, dst, tmp_path)
    assert not list(dst.parent.glob("*.copy_tmp.*")), "staging file left behind"
    assert not dst.exists()


@pytest.mark.skipif(os.name != "nt", reason="long-path behaviour is Windows-specific")
def test_folder_removable_sees_files_past_max_path(tmp_path, monkeypatch):
    # Path.is_file() is blind past 260 chars, so a real PDF in a deep folder
    # read as a "non-PDF entry" and repair refused to prune a verified
    # duplicate (F10010058 sat at 260 chars after a rename).
    root = tmp_path / "out"
    root.mkdir()
    name = "F10126106_A_DWG1.pdf"
    # Folder just under the 248-char directory limit so rglob can list it; the
    # file inside then crosses 260.
    pad = 246 - len(str(root)) - 1
    deep = root / ("d" * pad)
    deep.mkdir()
    f = deep / name
    assert len(str(f)) > 260, (len(str(f)), str(f))
    with open(fsops._native(f), "wb") as fh:
        fh.write(b"same bytes")
    # The native-aware helper must see it. (On a host with long paths enabled
    # Path.is_file also succeeds, so blindness itself is not asserted here -
    # GitHub's Windows runner has them enabled.)
    assert fsops._isfile(f)

    # Simulate a host WITHOUT long paths (GitHub's Windows runner has them
    # enabled, where the old Path.is_file() logic also succeeds). With the Path
    # view blind, only the native-aware guard can certify this folder.
    monkeypatch.setattr(Path, "is_file", lambda self: False)

    planned = {"F10126106_A_DWG1": [("PLANNED",)]}
    (root / "PLANNED").mkdir()
    (root / "PLANNED" / name).write_bytes(b"same bytes")

    ok, reason = fsops._folder_removable(deep, planned, root)
    assert ok, reason


@pytest.mark.skipif(os.name != "nt", reason="long-path behaviour is Windows-specific")
def test_deep_folder_removal_uses_a_prefixed_root(tmp_path):
    # A folder below MAX_PATH can still contain a child past it: plain
    # shutil.rmtree fails with WinError 3, so tree removal goes through
    # _native_tree. Pinned because the real repair hit exactly this.
    import shutil

    root = tmp_path / "out"
    root.mkdir()
    pad = 246 - len(str(root)) - 1
    deep = root / ("d" * pad)
    deep.mkdir()
    f = deep / "F10126106_A_DWG1.pdf"
    with open(fsops._native(f), "wb") as fh:
        fh.write(b"x")
    assert len(str(f)) > 260

    # What must hold on any host: recursive removal starts from a prefixed
    # root, and the tree is actually gone afterwards. (On a runner with long
    # paths enabled plain rmtree also succeeds, so its failure is not asserted.)
    prefixed = fsops._native_tree(deep)
    assert prefixed.startswith("\\\\?\\"), "recursive ops must use a prefixed root"
    shutil.rmtree(prefixed)
    assert not fsops._exists(deep)


@pytest.mark.skipif(os.name != "nt", reason="long-path behaviour is Windows-specific")
def test_run_lock_ownership_reads_past_max_path(tmp_path, monkeypatch):
    # The lock is created and utime'd through the prefixed view but was read
    # with plain Path.read_bytes(): at 260+ units the read went blind, every
    # caller read "stolen" (fail closed), and the run aborted at its first
    # lock check leaving a lock no later run could steal. Root at 238 units
    # puts the lock itself at exactly 260, the first unit needing the prefix.
    import shutil

    root = tmp_path / ("o" * (238 - fsops.path_units(tmp_path) - 1))
    root.mkdir()
    assert fsops.path_units(root) == 238, fsops.path_units(root)
    assert fsops.path_units(root / RUN_LOCK_NAME) == 260
    # Emulate a host with LongPathsEnabled off, where the unprefixed view is
    # blind past 260 units (GitHub's Windows runner has long paths enabled, so
    # without this the defect is invisible). The fixed code opens the prefixed
    # path, so it never goes through Path.read_bytes.
    real_read_bytes = Path.read_bytes

    def blind_read_bytes(self):
        if str(treescan.native(self)) != str(self):
            raise FileNotFoundError(2, "blind to long paths", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", blind_read_bytes)
    logged = []
    held = []
    try:
        lock = acquire_run_lock(root, False, logged.append)
        assert lock is not None
        held.append(lock)
        assert run_lock_lost(lock) is False
        assert fsops._heartbeat_beat(lock, fsops._heartbeats[str(lock)][3]) is True
        release_run_lock(lock)
        held.remove(lock)
        assert not fsops._exists(root / RUN_LOCK_NAME)

        # A leftover lock must not lock the tree out: the next run acquires.
        lock2 = acquire_run_lock(root, False, logged.append)
        assert lock2 is not None
        held.append(lock2)
        release_run_lock(lock2)
        held.remove(lock2)
        assert not fsops._exists(root / RUN_LOCK_NAME)
    finally:
        # An assertion above can abort before the release, and deleting the
        # tree alone would leave the heartbeat thread and its _heartbeats
        # entry alive for the rest of the process.
        for held_lock in held:
            release_run_lock(held_lock)
        shutil.rmtree("\\\\?\\" + str(tmp_path), ignore_errors=True)


@pytest.mark.skipif(os.name != "nt", reason="long-path behaviour is Windows-specific")
def test_run_lock_protects_an_output_root_past_max_path(tmp_path, monkeypatch):
    # "Is there a tree to protect?" was asked with Path.is_dir(), which is
    # blind past 260 units: a long output root read as absent, acquire_run_lock
    # returned None, and the run mutated the tree under no lock at all.
    import shutil

    root = tmp_path / ("o" * (262 - fsops.path_units(tmp_path) - 1))
    os.makedirs(fsops._native(root))
    assert fsops.path_units(root) == 262, fsops.path_units(root)
    real_is_dir = Path.is_dir

    def blind_is_dir(self):
        if str(treescan.native(self)) != str(self):
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", blind_is_dir)
    real_read_bytes = Path.read_bytes

    def blind_read_bytes(self):
        if str(treescan.native(self)) != str(self):
            raise FileNotFoundError(2, "blind to long paths", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", blind_read_bytes)
    held = []
    try:
        lock = acquire_run_lock(root, False, lambda m: None)
        assert lock is not None, "a long output root must still take the lock"
        held.append(lock)
        assert run_lock_lost(lock) is False
        release_run_lock(lock)
        held.remove(lock)
        assert not fsops._exists(root / RUN_LOCK_NAME)
    finally:
        # An assertion above can abort before the release, and deleting the
        # tree alone would leave the heartbeat thread and its _heartbeats
        # entry alive for the rest of the process.
        for held_lock in held:
            release_run_lock(held_lock)
        shutil.rmtree("\\\\?\\" + str(tmp_path), ignore_errors=True)


def test_longest_dest_path_refuses_an_unlistable_subtree(tmp_path, monkeypatch):
    # rglob swallows a scandir error and reports an unreadable folder as empty,
    # which reads as "shortest possible path" and lets a rename pass MAX_PATH
    # unnoticed. The walk must report the hole instead of guessing.
    folder = tmp_path / "SRC"
    (folder / "deep").mkdir(parents=True)
    (folder / "deep" / "F10126106.pdf").write_bytes(b"%PDF-1.4\n")
    real = os.scandir

    def blind(path):
        if os.path.basename(str(path)) == "deep":
            raise PermissionError(13, "denied")
        return real(path)

    monkeypatch.setattr(os, "scandir", blind)
    assert fsops.longest_dest_path(tmp_path / "DST", folder) is None


def test_longest_dest_path_keeps_the_empty_and_missing_folder_answers(tmp_path):
    # The refusal above must not swallow the two legitimate answers: an empty
    # folder maps to the target itself, and a folder that is not on disk (a
    # path a dry run has already renamed away) is unknown.
    empty = tmp_path / "EMPTY"
    empty.mkdir()
    assert fsops.longest_dest_path(tmp_path / "DST", empty) == tmp_path / "DST"
    assert fsops.longest_dest_path(tmp_path / "DST", tmp_path / "GONE") is None


def test_live_source_undoes_a_chain_of_relocations(tmp_path):
    # A folder relocated twice in one pass (moved, then its new name renamed)
    # leaves the planned path virtual twice over. Undoing a single hop lands on
    # an intermediate that is not on disk, so a dry run would refuse a rename
    # the real run performs.
    root = tmp_path / "out"
    (root / "A" / "SUB").mkdir(parents=True)
    (root / "A" / "SUB" / "F10126106.pdf").write_bytes(b"%PDF-1.4\n")
    moves = fsops.FolderMoves()
    moves[root / "A"] = root / "B"
    moves[root / "B"] = root / "C"

    planned = root / "C" / "SUB"
    assert not planned.exists()
    assert fsops.live_source(planned, moves) == root / "A" / "SUB"


def test_live_source_returns_none_for_a_move_cycle(tmp_path):
    # A cycle (or a path that no recorded move explains) must refuse rather
    # than loop: callers then skip the mutation.
    root = tmp_path / "out"
    (root / "A").mkdir(parents=True)
    moves = fsops.FolderMoves()
    moves[root / "A"] = root / "B"
    moves[root / "B"] = root / "A"

    assert fsops.live_source(root / "B" / "X", moves) is None
    assert fsops.live_source(root / "NOWHERE", moves) is None


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_folder_removable_refuses_a_junction_when_path_checks_are_blind(
        tmp_path, monkeypatch):
    # A host without long paths answers Path.is_dir() False for an entry past
    # MAX_PATH. The junction must still be refused: skipping it as a plain
    # directory would delete the folder around a subtree outside the tree.
    import subprocess

    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "F10126106.pdf").write_bytes(b"same")
    dup = root / "OLD"
    dup.mkdir()
    (dup / "F10126106.pdf").write_bytes(b"same")
    planned = {"F10126106": [("NEW",)]}
    (root / "NEW").mkdir()
    (root / "NEW" / "F10126106.pdf").write_bytes(b"same")

    link = dup / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    # Blind the path view for the junction only: rglob reads Path.is_dir() to
    # decide what to descend, so blinding every path would empty the walk
    # itself instead of reproducing a long entry the path view cannot stat.
    real_is_dir = Path.is_dir
    try:
        monkeypatch.setattr(
            Path, "is_dir",
            lambda self: False if self.name == "linked" else real_is_dir(self))
        ok, reason = fsops._folder_removable(dup, planned, root)
        assert ok is False
        assert "junction" in reason
    finally:
        os.rmdir(link)


def test_path_units_counts_utf16_code_units_on_windows():
    # MAX_PATH is a UTF-16 limit: an astral character is one code point but two
    # units, so a code-point count passes paths the OS then rejects.
    name = "\U0001F600" * 4
    assert fsops.path_units(name) == (8 if os.name == "nt" else 4)
    assert fsops.path_units("F10126106") == 9


@pytest.mark.skipif(os.name != "nt", reason="UTF-16 accounting is Windows-specific")
def test_longest_dest_path_selects_by_utf16_units(tmp_path):
    # Fewer code points can still be the longer path in UTF-16 units, and units
    # are what MAX_PATH counts: selecting by len() picks the wrong entry and
    # then reports a length no guard will ever compare.
    folder = tmp_path / "SRC"
    (folder / "ascii").mkdir(parents=True)
    (folder / "ascii" / ("a" * 40)).write_bytes(b"x")
    (folder / "emoji").mkdir()
    astral = "\U0001F600" * 30
    (folder / "emoji" / astral).write_bytes(b"x")

    longest = fsops.longest_dest_path(tmp_path / "DST", folder)
    assert longest.name == astral


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions are Windows-only")
def test_longest_dest_path_refuses_a_link_back_to_an_ancestor(tmp_path, monkeypatch):
    # Descending a directory link that points back up the tree recurses: on a
    # long-path host until RecursionError, otherwise until the growing path
    # fails. Either way the link is never part of the subtree, so it is refused
    # without being listed.
    import subprocess

    folder = tmp_path / "SRC"
    (folder / "SUB").mkdir(parents=True)
    (folder / "SUB" / "F10126106.pdf").write_bytes(b"x")
    link = folder / "SUB" / "back"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(folder)],
                          capture_output=True)
    if proc.returncode != 0:
        pytest.skip("junction creation not permitted")
    seen = []
    real = os.scandir

    def spy(path):
        seen.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    try:
        assert fsops.longest_dest_path(tmp_path / "DST", folder) is None
        assert not any(s.lower().endswith("back") for s in seen), seen
    finally:
        os.rmdir(link)


def test_longest_dest_path_refuses_a_tree_deeper_than_the_limit(tmp_path,
                                                               monkeypatch):
    # The walk is recursive: a tree deeper than the interpreter limit would
    # abort repair with RecursionError instead of refusing the operation.
    monkeypatch.setattr('fermi_organizer.fsops.TREE_MAX_DEPTH', 3)
    folder = tmp_path / 'SRC'
    deep = folder / 'a' / 'b' / 'c' / 'd'
    deep.mkdir(parents=True)
    (deep / 'F10126106.pdf').write_bytes(b'x')
    assert fsops.longest_dest_path(tmp_path / 'DST', folder) is None

    shallow = tmp_path / 'OK'
    (shallow / 'a' / 'b').mkdir(parents=True)
    (shallow / 'a' / 'b' / 'F10126106.pdf').write_bytes(b'x')
    measured = fsops.longest_dest_path(tmp_path / 'DST', shallow)
    assert measured is not None and measured.name == 'F10126106.pdf'


@pytest.mark.skipif(os.name != "nt", reason="prefixing is Windows-specific")
def test_native_prefixes_by_utf16_units(tmp_path):
    # 260 is a UTF-16 limit: a path of supplementary characters can be past it
    # and still count under 260 code points, so a len() threshold leaves it
    # unprefixed exactly where the prefix is needed.
    base = str(tmp_path)
    count = (259 - len(base) - 1) // 2 + 1
    path = base + "\\" + "\U0001F600" * count
    assert len(path) < 260
    assert len(path.encode("utf-16-le")) // 2 >= 260
    assert fsops._native(path).startswith("\\\\?\\")


def test_has_linked_ancestor_names_a_link_between_stop_and_path(tmp_path):
    # Direct pin for the symlink-escape guard: a link on the walk from stop
    # (exclusive) to path counts; a clean tree and the stop itself do not.
    import subprocess

    root = tmp_path / "tree"
    real = root / "a" / "real"
    real.mkdir(parents=True)
    link = root / "a" / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("symlink creation not permitted")
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(real)],
            capture_output=True)
        if proc.returncode != 0:
            pytest.skip("link creation not permitted")
    try:
        assert _has_linked_ancestor(link / "F10126106.pdf", root / "a") is True
        assert _has_linked_ancestor(real / "F10126106.pdf",
                                    root / "a") is False
        assert _has_linked_ancestor(link, link) is False
    finally:
        if link.is_symlink():
            link.unlink(missing_ok=True)
        elif os.name == "nt" and link.exists():
            os.rmdir(link)



def test_place_files_builds_one_copy_counter(tmp_path, monkeypatch):
    # place_files used to build its own counter and then call
    # ensure_placement_allowed, which built a second one: every depth-capped
    # subtree was walked twice and the first memo was thrown away.
    folder = tmp_path / "out"
    pdf = tmp_path / "F10126106.pdf"
    pdf.write_bytes(b"%PDF")
    calls = []
    real = fsops._copy_counter

    def counting(children):
        calls.append(children)
        return real(children)

    monkeypatch.setattr(fsops, "_copy_counter", counting)
    total = place_files({"F10126106": []}, ["F10126106"],
                        {"F10126106": pdf}, folder, True, lambda m: None)
    assert total == 1
    assert len(calls) == 1, f"copy counter built {len(calls)} times"


def test_run_lock_uncreatable_output_raises_lock_unavailable(tmp_path, monkeypatch):
    # The documented "uncreatable output exits 1" depends on the mapping: a
    # bare OSError would escape a caller's `except LockUnavailableError`.
    def boom(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(fsops.os, "makedirs", boom)
    with pytest.raises(LockUnavailableError):
        acquire_run_lock(tmp_path / "uncreatable", False, lambda m: None)


def test_move_folder_refuses_a_nested_pdf_the_plan_files_elsewhere(tmp_path):
    # A nested tree is this drawing's by construction only for a tree this
    # tool built. With a plan, a nested PDF the plan files outside the
    # destination is another drawing's file, and the move would bury it under
    # a folder its plan never names.
    out = tmp_path / "out"
    folder = out / "F10126106 PARENT PART"
    child = folder / "F10126107 CHILD PART"
    child.mkdir(parents=True)
    (folder / "F10126106.pdf").write_bytes(b"parent")
    (child / "F10126107.pdf").write_bytes(b"child")
    target = out / "F10126106 RENAMED PART"
    planned = {
        "F10126106": [("F10126106 RENAMED PART",)],
        # The plan files the child under a different parent entirely.
        "F10126107": [("OtherParent", "F10126107 CHILD PART")],
    }

    logged = []
    moved = {}
    assert fsops._move_folder("F10126106", folder, target, out, False,
                              logged.append, moved, {}, None,
                              planned=planned) is False

    assert folder.is_dir()
    assert not target.exists()
    assert moved == {}
    assert "folder shared with F10126107.pdf" in "\n".join(logged)
