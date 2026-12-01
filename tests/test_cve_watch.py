"""The Tesseract floor must be identical everywhere it is stated.

cve_watch.py compares upstream against TESS_PIN; README promises users a
floor; THIRD_PARTY_NOTICES.md records it. If they drift, the watcher either
cries wolf or stays silent on a real bump.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_tesseract_floor_in_sync():
    script = _read(".github/scripts/cve_watch.py")
    readme = _read("README.md")
    notices = _read("THIRD_PARTY_NOTICES.md")
    cli = _read("fermi_organizer/cli.py")

    script_pin = re.search(r'TESS_PIN = "([^"]+)"', script).group(1)
    readme_floor = re.search(r"(\d+\.\d+\.\d+) or newer recommended",
                             readme).group(1)
    notices_floor = re.search(r"(\d+\.\d+\.\d+)\+ recommended", notices).group(1)

    assert script_pin == readme_floor == notices_floor

    # The startup warning carries the floor a second time, as a tuple (defined
    # once in config.py and read by both cli.py and extraction.py) and in the
    # message it logs. Both are read here so a documentation bump cannot leave
    # the warning telling operators about a floor that no longer holds.
    config = _read("fermi_organizer/config.py")
    cli_floor = re.search(r"OCR_SECURITY_FLOOR = \((\d+), (\d+), (\d+)\)",
                          config)
    assert cli_floor, "config.py no longer defines OCR_SECURITY_FLOOR"
    assert ".".join(cli_floor.groups()) == script_pin, (
        f"_OCR_SECURITY_FLOOR is {'.'.join(cli_floor.groups())}, "
        f"TESS_PIN is {script_pin}")
    warning = re.search(r'is older than "\s*\n\s*"v(\d+\.\d+\.\d+);', cli)
    assert warning, "the startup warning no longer names a floor"
    assert warning.group(1) == script_pin, (
        f"the startup warning names v{warning.group(1)}, "
        f"TESS_PIN is {script_pin}")


def _pins(name, patterns):
    """{manifest: version} for `name`; a manifest that omits the pin maps None."""
    found = {}
    for manifest, pattern in patterns.items():
        match = re.search(pattern, _read(manifest), re.M)
        found[manifest] = match.group(1) if match else None
    return found


def test_dependency_pins_agree_across_manifests():
    """requirements.txt, pyproject.toml and the lock must pin the same release.

    CI installs only the hashed lock, so a manifest-only bump (dependabot's
    default) tests the old version and merges drift.
    """
    for name in ("pymupdf", "openpyxl"):
        pins = _pins(name, {
            "requirements.txt": rf"^{name}==([^\s#]+)",
            "pyproject.toml": rf'"{name}==([^"]+)"',
            "requirements.lock": rf"^{name}==([^\s\\]+)",
        })
        missing = sorted(f for f, v in pins.items() if v is None)
        assert not missing, f"{name} is not pinned in {missing}"
        assert len(set(pins.values())) == 1, f"{name} pins drift: {pins}"


def _load_watch():
    """Import .github/scripts/cve_watch.py as a module."""
    import importlib.util
    import sys

    path = ROOT / ".github" / "scripts" / "cve_watch.py"
    spec = importlib.util.spec_from_file_location("cve_watch", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cve_watch"] = mod
    spec.loader.exec_module(mod)
    return mod


def _bump(version):
    """`version` with its patch number raised by one."""
    major, minor, patch = (int(x) for x in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _below(version):
    """A release strictly below `version` (borrowing at a `.0` patch).

    `_bump(..., -1)` would produce `5.6.-1`, which `_ver_tuple` reads as
    patch 1 - newer than the floor, so the test would fail for the wrong
    reason the first time TESS_PIN lands on a `.0` patch.
    """
    major, minor, patch = (int(x) for x in version.split("."))
    if patch:
        return f"{major}.{minor}.{patch - 1}"
    if minor:
        return f"{major}.{minor - 1}.99"
    return f"{major - 1}.99.99"


def test_cve_watch_parses_and_runs_with_stubbed_network():
    # The watcher used to be a file no test ever imported: a syntax error or a
    # refactor break merged green and only the Monday cron failed. Import it and
    # run every check against stubbed endpoints.
    watch = _load_watch()
    tracked = []
    watch._open_watch_titles = lambda: []
    watch._track = lambda title, body: tracked.append(title)
    watch._get_json = lambda url: (
        # A newer release than whatever is pinned: the drift path must stay
        # exercised after a pin bump, so do not hard-code the current pin.
        {"info": {"version": "99.0"}} if "pymupdf" in url
        else {"info": {"version": "3.1.5"}} if "openpyxl" in url
        else {"tag_name": "v" + watch.TESS_PIN})
    watch._post_json = lambda url, payload: {"vulns": [
        {"id": "OSV-TEST-1", "summary": "test advisory"}]}
    watch.main()
    # pinned pymupdf vs latest 99.0 -> pin-drift issue; openpyxl current; OSV hits.
    assert any("PyMuPDF 99.0" in t for t in tracked)
    assert any("OSV-TEST-1" in t for t in tracked)
    assert not any("openpyxl 3.1.5 released" in t for t in tracked)


def test_advisory_query_failure_propagates():
    # A failed OSV call must not become an empty advisory list: that reported a
    # clean sweep over a closure it never inspected. The failure surfaces.
    import pytest

    watch = _load_watch()

    def boom(url, payload):
        raise OSError("network down")

    watch._post_json = boom
    with pytest.raises(OSError):
        watch.advisories_for("pymupdf", "1.28.2")


def test_advisory_check_fails_the_run_when_any_query_fails():
    # One unreachable endpoint must still query the rest (so a real advisory
    # after it is not hidden) and then exit nonzero, not 0.
    import pytest

    watch = _load_watch()
    pins = watch.locked_pins()
    assert len(pins) > 2
    failing = sorted(pins)[0]
    queried = []

    def flaky(pkg, ver):
        queried.append(pkg)
        if pkg == failing:
            raise OSError("boom")
        return []

    watch.advisories_for = flaky
    watch._track = lambda title, body: None
    with pytest.raises(SystemExit) as exc:
        watch.check_advisories([])
    assert exc.value.code == 1
    assert set(queried) == set(pins), "a failure must not stop later queries"


def test_advisory_check_treats_a_truncated_response_as_a_failed_query():
    # urlopen().read() raises http.client.IncompleteRead on a truncated
    # response: an HTTPException, not an OSError. It used to escape
    # check_advisories after the first pin, so the remaining pins were never
    # queried and the run died with a traceback instead of the reported gap.
    import http.client
    import pytest

    watch = _load_watch()
    pins = watch.locked_pins()
    failing = sorted(pins)[0]
    queried = []

    def flaky(pkg, ver):
        queried.append(pkg)
        if pkg == failing:
            raise http.client.IncompleteRead(b"partial")
        return []

    watch.advisories_for = flaky
    watch._track = lambda title, body: None
    with pytest.raises(SystemExit) as exc:
        watch.check_advisories([])
    assert exc.value.code == 1
    assert set(queried) == set(pins), "a truncated response must not stop later queries"


def test_advisory_check_covers_every_locked_distribution():
    # CI installs requirements.lock, so an advisory against a transitive pin
    # (numpy, onnxruntime, ...) must reach the watcher. Only the two manifest
    # pins were queried before, so those advisories were reported by no gate.
    watch = _load_watch()
    pins = watch.locked_pins()
    assert {"pymupdf", "openpyxl", "numpy", "onnxruntime"} <= set(pins)
    queried = []
    watch.advisories_for = lambda pkg, ver: queried.append((pkg, ver)) or []
    watch._track = lambda title, body: None
    watch.check_advisories([])
    assert set(queried) == set(pins.items())


def test_tesseract_release_detection_files_then_dedupes():
    # The detection branch no test reached before: a newer tag must file one
    # issue, and the same open title must suppress a duplicate. The tag is
    # derived from the floor so a floor bump does not make this vacuous.
    watch = _load_watch()
    newer = _bump(watch.TESS_PIN)
    tracked = []
    watch._get_json = lambda url: {"tag_name": "v" + newer}
    watch._track = lambda title, body: tracked.append(title)
    watch.check_tesseract([])
    assert len(tracked) == 1
    assert f"Tesseract {newer}" in tracked[0]

    watch.check_tesseract(tracked)
    assert len(tracked) == 1, "an open tracking issue must dedupe the next run"


def test_tesseract_floor_current_files_nothing():
    watch = _load_watch()
    tracked = []
    watch._track = lambda title, body: tracked.append(title)
    for tag in ("v" + watch.TESS_PIN, "v" + _below(watch.TESS_PIN), ""):
        watch._get_json = lambda url, tag=tag: {"tag_name": tag}
        watch.check_tesseract([])
    assert tracked == []


def test_gh_failure_aborts_instead_of_merging_blind():
    # A failed `gh issue list` must exit nonzero: continuing would create a
    # duplicate issue on every weekly run (the dedupe read never happened).
    watch = _load_watch()

    class _Res:
        returncode = 1
        stdout = ""
        stderr = "gh: not authenticated"

    watch._gh = lambda *args: _Res()
    try:
        watch._open_watch_titles()
    except SystemExit as e:
        assert e.code == 1
    else:
        raise AssertionError("a failed issue search must abort the watcher")
