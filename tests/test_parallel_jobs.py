"""Multiprocess path: jobs=2 parity + OCR event merge round-trip."""
import os

import pytest

from fermi_organizer import extraction
from fermi_organizer.runmodes import run_full


def _write_tree(make_pdf, folder):
    make_pdf(folder / "F10126106.pdf", [
        "FERMI PART LIST",
        "F10126107 CHILD PART",
        "NAME",
        "Parent",
    ])
    make_pdf(folder / "F10126107.pdf", [
        "NAME",
        "Child part",
        "USED ON",
        "F10126106",
    ])
    make_pdf(folder / "F10126108.pdf", ["NAME", "Standalone part"])


def test_run_full_jobs2_matches_jobs1(tmp_path, make_pdf):
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _write_tree(make_pdf, in_dir)

    extraction.OCR.reset(enabled=False)
    ctx1 = run_full(in_dir, tmp_path / "out1", True, lambda msg: None, jobs=1)
    extraction.OCR.reset(enabled=False)
    ctx2 = run_full(in_dir, tmp_path / "out2", True, lambda msg: None, jobs=2)

    assert set(ctx1) == set(ctx2)
    assert ctx1["counters"] == ctx2["counters"]
    assert ctx1["counters"]["copies"] == ctx2["counters"]["copies"] == 3
    assert ctx1["missing"] == ctx2["missing"] == []
    assert ctx1["orphans"] == ctx2["orphans"]
    assert ctx1["roots"] == ctx2["roots"]
    assert ctx1["used_on_bugs"] == ctx2["used_on_bugs"]
    assert ctx1["used_on_mismatches"] == ctx2["used_on_mismatches"]
    assert ctx1["names"] == ctx2["names"]
    assert ctx1 == ctx2


def _done_future(cf, value):
    f = cf.Future()
    f.set_result(value)
    return f


def test_run_parallel_uses_spawn_context(monkeypatch):
    import concurrent.futures as cf

    captured = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def submit(self, task, path):
            return _done_future(cf, task(path))

    monkeypatch.setattr(cf, "ProcessPoolExecutor", FakeExecutor)
    out = extraction.run_parallel(lambda p: (p.upper(), None), ["a", "b"], jobs=2)
    assert out == [("A",), ("B",)]  # trailing OCR delta stripped
    assert captured["mp_context"].get_start_method() == "spawn"


def test_run_parallel_merges_deltas_as_each_result_arrives(monkeypatch):
    # Consuming results as they complete is the point: a batch that fails
    # midway keeps the OCR events of the PDFs it did finish. list(ex.map(...))
    # merged nothing before the batch raised.
    import concurrent.futures as cf

    delta = {"F10126106.pdf": {"pages": [0], "used_on": [], "name": None,
                               "bom": [], "secs": 1.0}}

    class FailingExecutor:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def submit(self, task, path):
            f = cf.Future()
            if path == "a":
                f.set_result(task(path))
            else:
                f.set_exception(RuntimeError("worker died"))
            return f

    monkeypatch.setattr(cf, "ProcessPoolExecutor", FailingExecutor)
    # Deterministic completion order (submit order): a's delta merges first.
    monkeypatch.setattr(cf, "as_completed", lambda futures: iter(futures))
    with pytest.raises(RuntimeError):
        extraction.run_parallel(lambda p: (p, delta), ["a", "b"], jobs=2)
    assert extraction.OCR.events["F10126106.pdf"]["pages"] == {0}


def test_run_parallel_reports_progress_in_completion_order(monkeypatch):
    # Progress must tick as each worker finishes, not in input order: a slow
    # first PDF used to block every callback while later PDFs were already
    # done. Results still come back in input order.
    import concurrent.futures as cf

    made = {}
    ticks = []

    class FakeFuture:
        def __init__(self, value):
            self._value = value

        def result(self):
            return self._value

    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def submit(self, task, path):
            made[path] = FakeFuture(task(path))
            return made[path]

    monkeypatch.setattr(cf, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(cf, "as_completed",
                        lambda futures: iter([made["b"], made["a"],
                                              made["c"]]))
    out = extraction.run_parallel(
        lambda p: (p, None), iter(["a", "b", "c"]), jobs=2,
        progress=lambda done, total: ticks.append((done, total)))
    assert out == [("a",), ("b",), ("c",)], "input order must be restored"
    assert ticks == [(1, 3), (2, 3), (3, 3)]


def test_ocr_event_delta_merge_roundtrip():
    ocr = extraction._OcrContext()
    ocr.events["a.pdf"] = {"pages": {0}, "used_on": ["F10126106"],
                           "name": "Part", "bom": ["F10126107"], "secs": 1.0}
    delta = ocr.event_delta(set())
    assert delta["a.pdf"] == {"pages": [0], "used_on": ["F10126106"],
                              "name": "Part", "bom": ["F10126107"], "secs": 1.0}
    assert ocr.event_delta(set(delta)) == {}

    merged = extraction._OcrContext()
    merged.merge_events(delta)
    assert merged.events["a.pdf"]["pages"] == {0}
    assert merged.events["a.pdf"]["used_on"] == ["F10126106"]
    assert merged.events["a.pdf"]["name"] == "Part"
    assert merged.events["a.pdf"]["bom"] == ["F10126107"]
    assert merged.event_delta(set()) == delta
    merged.merge_events(None)
    assert merged.event_delta(set()) == delta


def test_ocr_worker_init_survives_a_failing_tesseract(monkeypatch):
    # The worker bootstrap re-enables OCR in each spawned interpreter; a
    # missing/broken Tesseract must degrade to text-only, never raise into the
    # pool (this was 1/7 covered).
    def boom():
        raise OSError("tesseract not found")

    monkeypatch.setattr(extraction.OCR, "ensure_tesseract", boom)
    extraction._ocr_worker_init(True)
    assert extraction.OCR.enabled is True
    assert "tesseract check failed" in (extraction.OCR.reason or "")
    extraction.OCR.reset(enabled=False)


def test_ocr_worker_init_disabled_skips_the_check(monkeypatch):
    called = []
    monkeypatch.setattr(extraction.OCR, "ensure_tesseract",
                        lambda: called.append(True) or True)
    extraction._ocr_worker_init(False)
    assert extraction.OCR.enabled is False
    assert called == []


def _point_tesseract_at(tmp_path, monkeypatch):
    """A real fake exe + an owned PATH, so detection can export without leaking."""
    install = tmp_path / "Tesseract-OCR"
    install.mkdir()
    exe = install / "tesseract.exe"
    exe.write_bytes(b"fake tesseract binary")
    monkeypatch.setenv("TESSERACT_EXE", str(exe))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)


def test_run_full_jobs1_primes_ocr_for_a_library_caller(tmp_path, make_pdf,
                                                       monkeypatch):
    # jobs=1 runs in the parent process, and only the CLI startup block (or a
    # pool worker's initializer) ever probed Tesseract. A library caller that
    # enabled OCR itself had available=False, so every scanned page was
    # recorded as scanned and then read text-only: the same input got its NAME
    # only at jobs >= 2.
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    _write_tree(make_pdf, in_dir)
    # Image-only page: no text layer, so only OCR can read its title block.
    make_pdf(in_dir / "F10126109.pdf", [])

    _point_tesseract_at(tmp_path, monkeypatch)

    class _Proc:
        stdout = b"tesseract 5.5.4"
        stderr = b""
        returncode = 0

    monkeypatch.setattr(extraction.subprocess, "run", lambda *a, **k: _Proc())

    def fake_words(page, issues=None, page_label=""):
        # Only stubbed where CI has no Tesseract: the sparse page.
        if page.get_text().strip():
            return []
        return [(72, 60, 110, 72, "NAME", 0, 0, 0),
                (120, 74, 200, 86, "SCANNED", 0, 0, 1),
                (210, 74, 260, 86, "PART", 0, 0, 2)]

    monkeypatch.setattr(extraction.OCR, "words_cached", fake_words)
    monkeypatch.setattr(extraction, "_ocr_words_zoom", lambda *a, **k: [])

    extraction.OCR.reset(enabled=True)
    assert extraction.OCR.available is False

    ctx = run_full(in_dir, tmp_path / "out", True, lambda msg: None, jobs=1)

    assert extraction.OCR.available is True
    assert ("F10126109", [1]) in ctx["scanned"]
    assert ctx["names"]["F10126109"] == "SCANNED PART"


def test_run_parallel_serial_probes_tesseract_once(tmp_path, monkeypatch):
    # One probe per run context: a broken install must not spawn a
    # `tesseract --version` per call, and a disabled run context must not
    # probe at all.
    _point_tesseract_at(tmp_path, monkeypatch)
    calls = []

    class _Proc:
        stdout = b"tesseract 5.5.4"
        stderr = b""
        returncode = 0

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(extraction.subprocess, "run", fake_run)
    extraction.OCR.reset(enabled=True)
    assert extraction.OCR.available is False

    for _ in range(3):
        out = extraction.run_parallel(lambda p: (p, {}), ["a.pdf"], jobs=1)
        assert out == [("a.pdf",)]

    assert extraction.OCR.available is True
    assert len(calls) == 1

    extraction.OCR.reset(enabled=False)
    extraction.run_parallel(lambda p: (p, {}), ["a.pdf"], jobs=1)
    assert len(calls) == 1


def test_run_parallel_serial_failed_probe_is_not_repeated(tmp_path, monkeypatch):
    # A failed probe records OCR.reason, so the serial branch does not spawn
    # `tesseract --version` again on every later phase of the same run.
    _point_tesseract_at(tmp_path, monkeypatch)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        raise OSError("tesseract is not runnable")

    monkeypatch.setattr(extraction.subprocess, "run", fake_run)
    extraction.OCR.reset(enabled=True)

    for _ in range(3):
        extraction.run_parallel(lambda p: (p, {}), ["a.pdf"], jobs=1)

    assert extraction.OCR.available is False
    assert extraction.OCR.reason is not None
    assert len(calls) == 1


def _trivial_task(path):
    """Picklable task for the pool branch: no OCR, empty event delta."""
    return path, {}


def test_run_parallel_pool_primes_the_parent_ocr(tmp_path, monkeypatch):
    # The organized-extraction cache fingerprint is read in the PARENT, and
    # the pool branch used to prime only its workers. A library caller with
    # jobs > 1 therefore fingerprinted the cache as Tesseract-less even when
    # it was installed, so records made without it were replayed as current.
    _point_tesseract_at(tmp_path, monkeypatch)

    class _Proc:
        stdout = b"tesseract 5.5.4"
        stderr = b""
        returncode = 0

    monkeypatch.setattr(extraction.subprocess, "run", lambda *a, **k: _Proc())
    extraction.OCR.reset(enabled=True)
    assert extraction.OCR.available is False

    assert extraction.run_parallel(_trivial_task, ["x"], jobs=2) == [("x",)]

    assert extraction.OCR.available is True
    assert extraction.OCR.version == "5.5.4"
