"""Build only the isolated rc4 guard. No changes to the pinned rc2 plugin."""
from pathlib import Path


def guard_bytes():
    guard = (Path(__file__).resolve().parents[4] / Path("plugins/dsh-byq/runtime/byq-continuation-budget.js")).read_bytes()
    # rc4 checks inherited names. Keep ADR-0085's empty inherited catalog,
    # with the same mandatory pre-execute guard for scope-local tools.
    before = b"/unknown global tool/"
    assert guard.count(before) == 1
    guard = guard.replace(before, rb'/^tools\.restrict\(\) names unknown inherited tools? "/')
    return guard
