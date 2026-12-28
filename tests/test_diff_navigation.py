"""Navigation within the visible portion of a unified diff."""

from triton_dotfiles.tui_textual.diff_navigation import hunk_positions, next_hunk


def test_headers_are_distinct_from_content_and_wrapping() -> None:
    """Only standalone hunk headings are destinations."""
    text = "--- local\n+++ backup\n@@ -1 +1 @@\n+@@ -3 +3 @@\n@@ -9 +9 @@\n+end"
    positions = hunk_positions(text, lambda block: block.count("\n") + 1)
    assert [row for row, _, _ in positions] == [2, 4]
    assert [text[start:end] for _, start, end in positions] == [
        "@@ -1 +1 @@",
        "@@ -9 +9 @@",
    ]
    wrapped = hunk_positions(text, lambda block: block.count("\n") + 2)
    assert [row for row, _, _ in wrapped] == [3, 6]
    assert not hunk_positions("No differences found", len)


def test_movement_from_scroll_and_boundaries() -> None:
    """Track the selected hunk even if several are clamped to the same scroll row."""
    rows = [2, 10, 16, 19]
    assert next_hunk(rows, 1, 0, None) == 0
    assert next_hunk(rows, -1, 0, None) == 3
    assert next_hunk(rows, 1, 12, (1, 10)) == 2
    assert next_hunk(rows, -1, 12, (1, 10)) == 1
    assert next_hunk(rows, 1, 10, (2, 10)) == 3
    assert next_hunk(rows, -1, 10, (3, 10)) == 2
    assert next_hunk(rows, 1, 10, (3, 10)) == 0
