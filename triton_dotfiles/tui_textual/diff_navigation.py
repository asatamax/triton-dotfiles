"""Hunk boundaries and movement within a displayed unified diff."""

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable


def hunk_positions(
    text: str, height: Callable[[str], int]
) -> list[tuple[int, int, int]]:
    """Return (display row, text start, text end) for each hunk heading."""
    positions = []
    row = start = 0
    for match in re.finditer(
        r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*$", text, re.MULTILINE
    ):
        if match.start() > start:
            row += height(text[start : match.start() - 1])
        positions.append((row, match.start(), match.end()))
        start = match.start()
    return positions


def next_hunk(
    rows: list[int], direction: int, scroll: int, previous: tuple[int, int] | None
) -> int:
    """Cycle through nonempty rows, reanchoring after a manual scroll."""
    if previous is not None and previous[1] == scroll:
        index = previous[0] + direction
    elif direction > 0:
        index = bisect_right(rows, scroll)
    else:
        index = bisect_left(rows, scroll) - 1
    return index % len(rows)
