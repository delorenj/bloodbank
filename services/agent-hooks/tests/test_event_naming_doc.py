"""docs/event-naming.md is the contract `bb contract` and the naming rules point at: its tables must render.

A merge once turned two entity-table rows into `|| ... ||` (an empty first cell in GFM, the row shifted
one column). This runs in the verify gate with the rest of the agent-hooks tests."""
from __future__ import annotations

from pathlib import Path

DOC = Path(__file__).resolve().parents[3] / "docs" / "event-naming.md"


def test_no_table_row_starts_or_ends_with_a_double_pipe():
    bad = []
    fence = False
    for number, line in enumerate(DOC.read_text().splitlines(), 1):
        if line.lstrip().startswith("```"):
            fence = not fence
        if fence or not line.startswith("|"):
            continue
        stripped = line.rstrip()
        if line.startswith("||") or stripped.endswith("||"):
            bad.append(number)
    assert not bad, f"docs/event-naming.md table rows with a doubled pipe at lines {bad}"


def test_every_row_of_a_table_has_the_same_cell_count_as_its_header():
    problems = []
    header_cells = None
    fence = False
    for number, line in enumerate(DOC.read_text().splitlines(), 1):
        if line.lstrip().startswith("```"):
            fence = not fence
        if fence:
            continue
        if not line.startswith("|"):
            header_cells = None
            continue
        # a pipe inside backticks (an enum like `a|b`) is not a cell break
        outside, tick = [], False
        for ch in line:
            if ch == "`":
                tick = not tick
            outside.append("" if tick and ch == "|" else ch)
        cells = "".join(outside).rstrip().count("|") - 1
        if header_cells is None:
            header_cells = cells
        elif cells != header_cells:
            problems.append((number, cells, header_cells))
    assert not problems, f"rows whose cell count differs from their table header (line, cells, header): {problems[:10]}"
