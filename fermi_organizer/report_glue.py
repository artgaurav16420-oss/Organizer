"""Tree-derived data for the Excel workbook.

The workbook is fed the explicit structured run context returned by
run_full / run_incremental / run_repair; the human-readable .txt log is user-facing only
and never parsed. `names_from_tree` remains the one structural fallback:
organized tree folders are named 'BASE NAME'.
"""
import re
from collections import defaultdict
from pathlib import Path

from .treescan import is_system_dir, walk_output_tree


def names_from_tree(output, dirs=None):
    """Stem->NAME from the organized tree itself: root folders are 'BASE NAME'.

    `dirs` is a `treescan.walk_output_tree` subdirectory list, for a caller
    that already walked the tree (the workbook does, so the same unchanged
    tree is not enumerated twice). Sorted root-level first, then by relative
    path: the old top-down walk visited every root folder before any nested
    one, so a root folder still wins over a stale nested copy, while the
    nested candidates keep the order that walk produced (it descended into
    each sorted child before moving on, which is lexicographic order on the
    path parts). Sorting by path alone is not enough - "A COP/a nested"
    precedes "B ROOT" - and a plain depth-first key would reorder the nested
    copies against each other.
    """
    names = {}
    conflicts = defaultdict(set)
    o = Path(output)
    if dirs is None:
        if not o.is_dir():
            return names
        dirs = walk_output_tree(o)["dirs"]
    for d in sorted((Path(d) for d in dirs),
                    key=lambda p: (len(p.relative_to(o).parts) != 1,
                                   p.relative_to(o).parts)):
        rel = d.relative_to(o)
        if is_system_dir(d.name) or " " not in d.name:
            continue
        if is_system_dir(rel.parts[0]):
            continue
        base, _, name_part = d.name.partition(" ")
        if not re.match(r"^F(?:C)?\d+$", base):
            continue
        # Prefer the authoritative root-level name over any stale
        # nested copy that happens to share the same base stem.
        if len(rel.parts) != 1 and base in conflicts:
            continue
        if name_part:
            conflicts[base].add(name_part)
    for base, cands in conflicts.items():
        if len(cands) == 1:
            names[base] = next(iter(cands))
        else:
            names[base] = sorted(cands)[0]  # deterministic pick on conflict
    return names
