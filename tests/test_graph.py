"""Unit tests for fermi_organizer.graph."""
from collections import defaultdict
from pathlib import Path

from fermi_organizer.config import MAX_PATH, TREE_MAX_DEPTH
from fermi_organizer.graph import (
    StemIndex,
    _edit1,
    break_cycles,
    collect_reachable,
    find_used_on_bugs,
    find_used_on_mismatches,
    is_chk_stem,
    match_pdfs,
    planned_paths,
    revision_letter_rank,
    revision_rank,
    revision_token,
    sheet_token,
    snap_ref,
    split_superseded,
    used_on_bases,
)
from fermi_organizer.naming import (
    build_folder_names,
    folder_name_for,
    sanitize_folder_name,
)


def test_edit1():
    # Identical strings: 0 edits -> False
    assert not _edit1("F10126106", "F10126106")
    assert not _edit1("", "")

    # Length difference > 1 -> False
    assert not _edit1("F10126106", "F101261")
    assert not _edit1("F101261", "F10126106")

    # Equal length: exactly 1 substitution -> True
    assert _edit1("F10126106", "F10126107")
    assert _edit1("cat", "bat")
    assert _edit1("cat", "cot")
    assert _edit1("cat", "car")

    # Equal length: > 1 substitutions -> False
    assert not _edit1("cat", "dog")
    assert not _edit1("F10126106", "F10126177")

    # Length diff 1: exactly 1 insertion / deletion -> True
    # Start
    assert _edit1("cat", "scat")
    assert _edit1("scat", "cat")
    # Middle
    assert _edit1("cat", "cart")
    assert _edit1("cart", "cat")
    # End
    assert _edit1("cat", "cats")
    assert _edit1("cats", "cat")
    # Empty vs single char
    assert _edit1("", "a")
    assert _edit1("a", "")

    # Length diff 1: multiple character mismatches -> False
    assert not _edit1("abc", "ax")
    assert not _edit1("ax", "abc")

    # Symmetry check
    pairs = [
        ("abc", "abc"),
        ("abc", "a"),
        ("cat", "bat"),
        ("cat", "dog"),
        ("cat", "scat"),
        ("abc", "ax"),
    ]
    for x, y in pairs:
        assert _edit1(x, y) == _edit1(y, x)


def test_is_chk_stem():
    assert is_chk_stem("F10126106_CHK")
    assert is_chk_stem("F10126106_CHK_A")
    assert is_chk_stem("F10126106_A_CHK")
    assert not is_chk_stem("F10126106")
    assert not is_chk_stem("F10126106_A")


def test_snap_ref_unique_near_miss_and_confusions():
    stems = {"F10126106", "F10126107", "F10126108_A"}
    # Exact/base matches need no snapping.
    assert snap_ref("F10126107", stems) is None
    assert snap_ref("F10126108", stems) is None
    # A clean F+8-digit read is trusted even when one digit from a known base:
    # it is either right or a genuine missing reference (Teamcenter list).
    assert snap_ref("F10116106", stems) is None
    assert snap_ref("F10126105", stems) is None
    # Wrong length (9 digits): the extra digit is dropped when unique.
    assert snap_ref("F101261066", stems) == "F10126106"
    assert snap_ref("F1012610", stems) is None  # one edit from two bases
    # OCR confusions (O->0) applied before the membership check.
    assert snap_ref("F1O1261O6", stems) == "F10126106"
    assert snap_ref("F101261O6", stems) == "F10126106"
    # No candidate at all stays untouched.
    assert snap_ref("F99999999", stems) is None
    assert snap_ref("", stems) is None


def test_snap_ref_ambiguous_returns_none():
    stems = {"F10126105", "F10126107"}
    # One edit away from both bases: never rewrite arbitrarily.
    assert snap_ref("F10126106", stems) is None


def test_revision_letter_rank():
    assert revision_letter_rank("F10126106") == 0
    assert revision_letter_rank("F10126106___") == 0
    assert revision_letter_rank("F10126106_A") == 1
    assert revision_letter_rank("F10126106_a") == 1
    assert revision_letter_rank("F10126106_B") == 2
    assert revision_letter_rank("F10126106_CHK") == 0


def test_revision_rank_chk_below_all_dwg():
    """CHK drawings rank below every DWG revision but stay ordered among
    themselves."""
    assert revision_rank("F10126106_CHK") == -1000
    assert revision_rank("F10126106") == 0
    assert revision_rank("F10126106_A") == 1
    assert revision_rank("F10126106_B") == 2
    assert (revision_rank("F10126106_CHK")
            < revision_rank("F10126106")
            < revision_rank("F10126106_A")
            < revision_rank("F10126106_B"))


def test_revision_rank_two_letter_bijective_base26():
    """Two-letter revisions use bijective base-26 (AA=27) and outrank every
    single letter; CHK and sheet tokens are unaffected."""
    # A=1 .. Z=26, AA=27, AB=28 (bijective base-26): two-letter revisions
    # outrank every single letter instead of tying with no revision.
    assert revision_letter_rank("F10038961_AA") == 27
    assert revision_letter_rank("F10038961_AB") == 28
    assert revision_letter_rank("F10038961_ZZ") == 702
    assert revision_rank("F10038961_AA") == 27
    assert revision_rank("F10038961_aa") == 27
    assert revision_rank("F10038961_AA") > revision_rank("F10038961_Z")
    assert revision_rank("F10038961_AA") > revision_rank("F10038961_A")
    # Single-letter behavior is unchanged.
    assert revision_rank("F10038961_A") == 1
    assert revision_rank("F10038961_Z") == 26
    # CHK floor: even the highest two-letter rank stays below no-revision.
    assert revision_rank("F10038961_ZZ_CHK") == -1000 + 702
    assert revision_rank("F10038961_ZZ_CHK") < revision_rank("F10038961")
    # Sheet tokens and other non-letter tokens are not revisions.
    assert revision_letter_rank("F10038961___DWG2") == 0
    assert revision_letter_rank("F10038961_DWG2") == 0
    assert revision_letter_rank("F10038961_CHK") == 0


def test_split_superseded_keeps_highest_revision_per_base(tmp_path):
    dummy = tmp_path / "dummy.pdf"
    index = {
        "F10126106": dummy,
        "F10126106_A": dummy,
        "F10126106_B": dummy,
        "F10126107": dummy,
        "F10126107_CHK": dummy,
        "F10126108_A": dummy,
    }
    active, old = split_superseded(index)
    assert set(active) == {"F10126106_B", "F10126107", "F10126108_A"}
    assert set(old) == {"F10126106", "F10126106_A", "F10126107_CHK"}
    assert set(active) | set(old) == set(index)


def test_split_superseded_keeps_sibling_sheets(tmp_path):
    """Sibling sheets of one drawing are not rival revisions: dropping a
    sheet would drop its BOM (its children would surface as orphans)."""
    dummy = tmp_path / "dummy.pdf"
    index = {
        "F10038961___DWG1": dummy,
        "F10038961___DWG2": dummy,
        "F10038961_B___DWG1": dummy,
        "F10038961_B___DWG2": dummy,
        "F10038961_B_CHK": dummy,
    }
    active, old = split_superseded(index)
    assert set(active) == {"F10038961_B___DWG1", "F10038961_B___DWG2"}
    assert set(old) == {"F10038961___DWG1", "F10038961___DWG2",
                        "F10038961_B_CHK"}
    assert set(active) | set(old) == set(index)


def test_split_superseded_plain_and_sheet_tie_keeps_all(tmp_path):
    """A plain stem tied with its sheeted export(s) is one more sheet, not a
    winner: both stay active, so the sheet's BOM is not dropped."""
    dummy = tmp_path / "dummy.pdf"
    active, old = split_superseded({"F10126106": dummy,
                                    "F10126106___DWG1": dummy})
    assert set(active) == {"F10126106", "F10126106___DWG1"}
    assert old == {}

    active, old = split_superseded({
        "F10126106_B": dummy,
        "F10126106_B___DWG1": dummy,
        "F10126106_B___DWG2": dummy,
    })
    assert set(active) == {"F10126106_B", "F10126106_B___DWG1",
                           "F10126106_B___DWG2"}
    assert old == {}


def test_split_superseded_mixed_tie_order_independent(tmp_path):
    """The mixed plain + sheeted tie keeps the same set for both insertion
    orders (sorted first-seen per sheet token)."""
    dummy = tmp_path / "dummy.pdf"
    forward = split_superseded({"F10126106": dummy, "F10126106___DWG1": dummy,
                                "F10126106___DWG1_XML2348": dummy})
    reverse = split_superseded({"F10126106___DWG1_XML2348": dummy,
                                "F10126106___DWG1": dummy, "F10126106": dummy})
    assert set(forward[0]) == set(reverse[0]) == \
        {"F10126106", "F10126106___DWG1"}
    assert set(forward[1]) == set(reverse[1]) == {"F10126106___DWG1_XML2348"}


def test_split_superseded_same_token_still_collapses_with_plain(tmp_path):
    """Duplicate exports of one sheet collapse to the sorted-first, even when
    a plain stem keeps the same base active."""
    dummy = tmp_path / "dummy.pdf"
    active, old = split_superseded({
        "F10126106": dummy,
        "F10126106___DWG1_XML2348": dummy,
        "F10126106___DWG1_XML2347": dummy,
    })
    assert set(active) == {"F10126106", "F10126106___DWG1_XML2347"}
    assert set(old) == {"F10126106___DWG1_XML2348"}


def test_match_pdfs_plain_and_sheet_parity():
    """match_pdfs uses the same sheet-winner policy: a reference to the base
    returns the plain stem and one stem per distinct sheet token."""
    stems = {"F10126106", "F10126106___DWG1"}
    assert match_pdfs("F10126106", stems) == ["F10126106", "F10126106___DWG1"]
    stems = {"F10126106___DWG1", "F10126106___DWG2", "F10126106___DWG2_X"}
    assert match_pdfs("F10126106", stems) == \
        ["F10126106___DWG1", "F10126106___DWG2"]


def test_match_pdfs_exact_stem_expands_its_sheet_group():
    """An exact, processable reference (bare number) expands within its own
    base: the plain stem keeps its sibling sheets, and no other base leaks
    in."""
    stems = {"F10126106", "F10126106___DWG1", "F10126106___DWG2",
             "F10126107", "F10126108___DWG1"}
    assert match_pdfs("F10126106", stems) == \
        ["F10126106", "F10126106___DWG1", "F10126106___DWG2"]
    assert match_pdfs("F10126107", stems) == ["F10126107"]
    # A same-base stem in a different revision rank is not expanded into.
    assert match_pdfs("F10126106", {"F10126106", "F10126106_A"}) == \
        ["F10126106"]
    # Same-token duplicate exports still collapse to the sorted-first.
    dupes = {"F10126106", "F10126106___DWG1_XML2347",
             "F10126106___DWG1_XML2348"}
    assert match_pdfs("F10126106", dupes) == \
        ["F10126106", "F10126106___DWG1_XML2347"]


def test_split_superseded_order_independent(tmp_path):
    """Tie resolution keeps the same sheets for both dict insertion orders
    (sorted first-seen per sheet token); the plain stem and its sheeted
    export both stay active."""
    dummy = tmp_path / "dummy.pdf"
    forward = split_superseded({"F10126106": dummy, "F10126106___DWG1": dummy})
    reverse = split_superseded({"F10126106___DWG1": dummy, "F10126106": dummy})
    assert set(forward[0]) == set(reverse[0]) == \
        {"F10126106", "F10126106___DWG1"}
    assert set(forward[1]) == set(reverse[1]) == set()

    # Same-token duplicates keep the lexicographically first export in both
    # insertion orders.
    a = split_superseded({"F10126107___DWG1_XML2348": dummy,
                          "F10126107___DWG1_XML2347": dummy})
    b = split_superseded({"F10126107___DWG1_XML2347": dummy,
                          "F10126107___DWG1_XML2348": dummy})
    assert set(a[0]) == set(b[0]) == {"F10126107___DWG1_XML2347"}


def test_split_superseded_dedupes_duplicate_sheet_variants(tmp_path):
    """Duplicate exports of the SAME sheet (same sheet token, different
    trailing token) collapse to one stem; distinct sheets all stay."""
    dummy = tmp_path / "dummy.pdf"
    index = {
        "F10038961___DWG1": dummy,
        "F10038961___DWG1_XML2347": dummy,
        "F10038961___DWG1_XML2348": dummy,
        "F10038961___DWG2": dummy,
    }
    active, old = split_superseded(index)
    assert set(active) == {"F10038961___DWG1", "F10038961___DWG2"}
    assert set(old) == {"F10038961___DWG1_XML2347",
                        "F10038961___DWG1_XML2348"}


def test_match_pdfs_exact_and_revision_pick():
    stems = {"F10126107", "F10126107_A", "F10126107_B", "F10126108"}
    assert match_pdfs("F10126107", stems) == ["F10126107"]
    assert match_pdfs("F10126107", {"F10126107_A", "F10126107_B"}) == ["F10126107_B"]
    assert match_pdfs("F10126107", {"F10126107_C"}) == ["F10126107_C"]
    assert match_pdfs("F10126107_A", stems) == ["F10126107_A"]
    assert match_pdfs("F10126109", stems) == []


def test_match_pdfs_sibling_sheets_all_children():
    # A reference lists the drawing, not one sheet: both sibling sheets are
    # children (each keeps its own BOM).
    stems = {"F10126106_A___DWG1", "F10126106_A___DWG2", "F10126107"}
    assert match_pdfs("F10126106_A", stems) == \
        ["F10126106_A___DWG1", "F10126106_A___DWG2"]
    assert match_pdfs("F10126106", {"F10126106___DWG1", "F10126106___DWG2"}) == \
        ["F10126106___DWG1", "F10126106___DWG2"]


def test_match_pdfs_dedupes_duplicate_sheet_variants():
    # Duplicate exports of one sheet collapse; the other sheet stays.
    stems = {"F10126106___DWG1", "F10126106___DWG1_XML2347",
             "F10126106___DWG1_XML2348", "F10126106___DWG2"}
    assert match_pdfs("F10126106", stems) == \
        ["F10126106___DWG1", "F10126106___DWG2"]


def test_match_pdfs_negative_lookahead_blocks_loose_prefix():
    assert match_pdfs("F12345", {"F123456"}) == []
    assert match_pdfs("F12345", {"F123456", "F123457_A"}) == []


def test_sanitize_folder_name_windows_illegal_chars():
    assert sanitize_folder_name('A/B:C*D?E"F<G>H|I') == "A-B-C-D-EF-G-H-I"
    assert sanitize_folder_name("a\\b") == "a-b"
    assert sanitize_folder_name("Name...") == "Name"
    assert sanitize_folder_name("  A   B  ") == "A B"


def test_folder_name_for_uses_base_and_name():
    assert folder_name_for("F10126106", {"F10126106": 'Assembly "bracket"'}) == \
        "F10126106 Assembly bracket"
    assert folder_name_for("F10126106_A", {"F10126106_A": "Bracket"}) == "F10126106 Bracket"
    assert folder_name_for("F10126106", {}) == "F10126106"
    assert folder_name_for("F10126106", {"F10126106": "   "}) == "F10126106"


def test_used_on_bases():
    assert used_on_bases(["F10126106", "f10126107_a", "FC100", "junk", None]) == \
        {"F10126106", "F10126107"}


def test_find_used_on_mismatches_flags_missing_parent():
    out = find_used_on_mismatches({"F10126106": {"F10126107"}}, {"F10126107": []})
    assert out == [("F10126106", "F10126107", [])]


def test_find_used_on_mismatches_revision_insensitive():
    out = find_used_on_mismatches({"F10126106": {"F10126107"}},
                                  {"F10126107": ["F10126106_A"]})
    assert out == []


def test_find_used_on_mismatches_reports_actual_values():
    out = find_used_on_mismatches(
        {"F10126106": {"F10126107"}},
        {"F10126107": ["F10000001", "F10000002", "F10000001"]})
    assert out == [("F10126106", "F10126107", ["F10000001", "F10000002"])]


def test_find_used_on_mismatches_skips_self_edges_and_sorts():
    out = find_used_on_mismatches(
        {"F10126106": {"F10126107", "F10126106"}, "F10126107": {"F10126108"}},
        {"F10126107": [], "F10126108": ["F10126107"]})
    assert out == [("F10126106", "F10126107", [])]


def test_find_used_on_bugs_flags_parent_not_in_bom():
    bom_edges = {"F10126106": {"F10126107"}}
    used_on_of = {"F10126107": ["F10126106", "F10126108"]}
    stems = {"F10126106", "F10126107", "F10126108"}
    # F10126108 is named in C's USED ON but its BOM does not list C.
    assert find_used_on_bugs(bom_edges, used_on_of, stems) == \
        [("F10126108", "F10126107")]
    # Duplicate USED ON values still report a single bug entry.
    assert find_used_on_bugs(
        bom_edges, {"F10126107": ["F10126108", "F10126108"]}, stems) == \
        [("F10126108", "F10126107")]


def test_find_used_on_bugs_ignores_consistent_used_on():
    bom_edges = {"F10126106": {"F10126107"}}
    used_on_of = {"F10126107": ["F10126106"]}
    stems = {"F10126106", "F10126107"}
    assert find_used_on_bugs(bom_edges, used_on_of, stems) == []


def test_match_pdfs_golden_results_are_unchanged_by_the_index():
    # Expectations pinned from the pre-change scan-based implementation, so a
    # future "optimisation" of the index has an oracle: the exact branch, the
    # revision-prefix branch, the loose boundary, the sheet-set exception, CHK,
    # FC component stems and plain misses.
    stems = {
        "F10126106", "F10126107_A", "F10126107_B", "F10126107_B___DWG1",
        "F10126107_B___DWG2", "F10126107_B_XML2347", "F10126108", "FC10012345",
        "F10126108_CHK", "F10126999_A",
    }
    expected = [
        ("F10126107", ["F10126107_B", "F10126107_B___DWG1",
                       "F10126107_B___DWG2"]),
        ("F10126107_B", ["F10126107_B", "F10126107_B___DWG1",
                         "F10126107_B___DWG2"]),
        ("F10126108", ["F10126108"]),
        ("F10126106", ["F10126106"]),
        ("FC10012345", ["FC10012345"]),
        ("F1012610", []),
        ("F1012610X", []),
        ("F10126999", ["F10126999_A"]),
        ("F1012699", []),
        ("ZZZ", []),
        ("F10126107_B___DWG1", ["F10126107_B", "F10126107_B___DWG1",
                               "F10126107_B___DWG2"]),
        ("F10126108_CHK", ["F10126108_CHK"]),
        ("", []),
    ]
    index = StemIndex(stems)

    for value, want in expected:
        assert match_pdfs(value, index) == want, value
        assert match_pdfs(value, stems) == want, value


def test_match_pdfs_stays_fast_with_an_index():
    # Guard against the quadratic matcher coming back: with an index, 2,000
    # references against 8,000 drawings (16,000 stems) take tens of
    # milliseconds; the old rescan-per-reference was Θ(refs x stems). The bound
    # stays generous - a quadratic regression still takes orders of magnitude
    # longer - but wall-clock on a saturated shared runner is not a code
    # defect, so it is set where CI noise cannot reach it.
    # (That the hot loops actually pass an index is pinned separately, in
    # test_runmodes.py.)
    import time

    stems = set()
    for i in range(8000):
        stems.add(f"F{10000000 + i:08d}")
        stems.add(f"F{10000000 + i:08d}_A")
    refs = [f"F{10000000 + i:08d}" if i % 2 else f"F{20000000 + i:08d}"
            for i in range(2000)]

    index = StemIndex(stems)
    start = time.perf_counter()
    for ref in refs:
        match_pdfs(ref, index)
    elapsed = time.perf_counter() - start

    assert elapsed < 10.0, f"match_pdfs took {elapsed:.2f}s for 2,000 refs x 16,000 stems"


def test_break_cycles_breaks_a_bom_cycle():
    # BOM cycle A -> B -> A: one back-edge is removed, the cycle is gone.
    children = defaultdict(set, {"A": {"B"}, "B": {"A"}})
    parents = defaultdict(set, {"A": {"B"}, "B": {"A"}})
    removed = break_cycles(children, parents, lambda msg: None)

    assert len(removed) == 1
    a, b = removed[0]
    assert {a, b} == {"A", "B"}
    assert not (b in children.get(a, ()) and a in children.get(b, ()))


def test_break_cycles_iterative_below_default_recursion_limit():
    # Regression for the iterative rewrite: a 600-deep chain must traverse
    # with a recursion limit far below the traversal depth (the recursive
    # version raised RecursionError here).
    import sys

    children = {f"F{10126000 + i}": [f"F{10126001 + i}"] for i in range(600)}
    children["F10126599"] = []
    logged = []
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(300)
    try:
        removed = break_cycles(children, {}, logged.append)
    finally:
        sys.setrecursionlimit(limit)
    assert removed == []
    assert sum("cycle search stopped" in m for m in logged) == 1


def test_collect_reachable_includes_roots_and_terminates_on_cycles():
    children = {"A": {"B", "C"}, "B": {"A"}, "C": set()}
    assert collect_reachable(children, ["A"]) == {"A", "B", "C"}
    assert collect_reachable(children, ["D"]) == {"D"}
    assert collect_reachable(children, []) == set()


def test_build_folder_names_shortens_to_path_limit(tmp_path):
    base_folder = Path("C:/" + "d" * 60)
    long_parent = "Assembly of the cryogenic system with a deliberately long descriptive name " * 4
    long_child = "Bracket sub-component with an equally long descriptive parent name " * 4
    children = {"F10126106": {"F10126107"}}
    roots = ["F10126106"]
    index = {"F10126106": Path("F10126106.pdf"),
             "F10126107": Path("F10126107.pdf")}
    names_of = {"F10126106": long_parent, "F10126107": long_child}
    logged = []

    names = build_folder_names(children, roots, index, names_of,
                               base_folder, logged.append)

    root_target = base_folder / names["F10126106"] / index["F10126106"].name
    child_target = (base_folder / names["F10126106"] / names["F10126107"]
                    / index["F10126107"].name)
    assert len(str(root_target)) <= MAX_PATH
    assert len(str(child_target)) <= MAX_PATH
    for stem in ("F10126106", "F10126107"):
        assert names[stem].startswith(stem.split("_")[0])
        assert names[stem] != folder_name_for(stem, names_of)
    assert any("folder name shortened" in m for m in logged)
    assert not any("still exceed" in m for m in logged)


def test_planned_paths_mirrors_placement():
    children = {"F1": {"F2", "F3"}, "F2": {"F4"}}
    names = {"F1": "F1 ROOT PART", "F2": "F2 MID", "F4": "F4 LEAF"}
    planned = planned_paths(children, ["F1"], names)
    assert planned["F1"] == [("F1 ROOT PART",)]
    assert planned["F2"] == [("F1 ROOT PART", "F2 MID")]
    assert planned["F3"] == [("F1 ROOT PART", "F3")]        # name falls back to stem
    assert planned["F4"] == [("F1 ROOT PART", "F2 MID", "F4 LEAF")]


def test_planned_paths_lists_every_claimant():
    # A part claimed by two parents is planned at both paths: placement copies
    # it under each claimant, so repair must not collapse the pair.
    planned = planned_paths({"F1": {"F3"}, "F2": {"F3"}}, ["F1", "F2"], {})
    assert planned["F3"] == [("F1", "F3"), ("F2", "F3")]


def test_planned_paths_reaches_the_placement_depth_cap():
    # place_files places depth 0..TREE_MAX_DEPTH (TREE_MAX_DEPTH + 1 copies);
    # planned_paths stopped one level earlier, so repair never reconciled the
    # deepest folder placement had created.
    stems = [f"F{10126000 + i}" for i in range(TREE_MAX_DEPTH + 2)]
    children = {stem: [nxt] for stem, nxt in zip(stems, stems[1:], strict=False)}
    planned = planned_paths(children, [stems[0]], {})

    deepest = stems[TREE_MAX_DEPTH]                        # depth == the cap
    assert planned[deepest] == [tuple(stems[:TREE_MAX_DEPTH + 1])]
    assert stems[TREE_MAX_DEPTH + 1] not in planned        # one past the cap


def test_collect_reachable_bfs_cycles_and_self():
    # Traversal semantics live here, on the helper the organizer calls.
    children = {"A": {"B"}, "B": {"C"}, "C": set(), "X": {"Y"}, "Y": {"X"}}
    assert collect_reachable(children, ["A"]) == {"A", "B", "C"}
    assert collect_reachable(children, ["A"]) >= {"A"}
    assert "A" not in collect_reachable(children, ["C"])
    assert collect_reachable(children, ["Y"]) == {"X", "Y"}
    assert collect_reachable(children, ["A", "X"]) == {"A", "B", "C", "X", "Y"}
    assert collect_reachable(children, []) == set()
    assert collect_reachable(children, ["MISSING"]) == {"MISSING"}


def test_revision_token_accepts_two_letter_revisions():
    # A..Z and AA..ZZ are revisions; CHK/DWG2/empty are not.
    assert revision_token("F10126106_A") == "A"
    assert revision_token("F10126106_AA") == "AA"
    assert revision_token("F10126106_zz") == "ZZ"
    assert revision_token("F10126106") == ""
    assert revision_token("F10126106___") == ""
    assert revision_token("F10126106_CHK") == ""
    assert revision_token("F10126106_DWG2") == ""
    assert revision_token("F10126106_AAA") == ""
    # The rank and the token agree for every accepted token.
    for stem in ("F1_A", "F1_Z", "F1_AA", "F1_AZ", "F1_ZZ"):
        assert revision_letter_rank(stem) > 0
        assert revision_token(stem) == stem.split("_")[1]


def test_revision_token_skips_empty_separator_segments():
    # Repeated separators ('F10126106--B' -> 'F10126106__B') must not hide
    # the revision; non-revision tokens still are not revisions.
    assert revision_token("F10126108__B") == "B"
    assert revision_token("F10126108__AA") == "AA"
    assert revision_token("F10126108__CHK") == ""
    assert revision_token("F10126108__") == ""
    assert revision_letter_rank("F10126108__AA") == 27
    dummy = Path("dummy.pdf")
    active, old = split_superseded({"F10126108_A": dummy,
                                    "F10126108__B": dummy})
    assert set(active) == {"F10126108__B"}
    assert set(old) == {"F10126108_A"}


def test_run_full_doubled_separator_keeps_the_newer_revision(tmp_path, make_pdf):
    """A doubled separator in the export name ('F10126108--B', canonical
    stem 'F10126108__B') must not hide the revision from placement: B ranks
    above A, so B is the live copy and the older A is archived."""
    from fermi_organizer.runmodes import run_full

    in_dir = tmp_path / "in"
    in_dir.mkdir()
    make_pdf(in_dir / "F10126108-A.pdf", ["NAME", "Revision A part"])
    make_pdf(in_dir / "F10126108--B.pdf", ["NAME", "Revision B part"])

    logged = []
    run_full(in_dir, tmp_path / "out", False, logged.append, jobs=1)
    out = tmp_path / "out"
    text = "\n".join(logged)

    assert "Found 1 superseded revision(s) - will be placed in _superseded/" \
        in text
    assert "  F10126108__B: 0 unique FERMI# (text-fallback)" in text
    live = [p for p in out.rglob("F10126108*.pdf")
            if p.parent.name != "_superseded"]
    assert len(live) == 1
    assert live[0].name == "F10126108--B.pdf"
    assert (out / "_superseded" / "F10126108-A.pdf").is_file()


def test_sheet_token_is_the_public_rule():
    assert sheet_token("F10038961_A___DWG2") == "DWG2"
    assert sheet_token("F10038961___DWG1_XML2347") == "DWG1"
    assert sheet_token("F10038961_A") is None
    # The workbook's old copy accepted any 'DWG<digits>' prefix; the shared
    # rule is anchored, so a longer token is not a sheet.
    assert sheet_token("F10038961_A_DWG12X") is None
