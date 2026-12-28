"""Status and path navigation checks without a terminal or app."""

import pytest

from triton_dotfiles.tui_textual.file_navigation import (
    FileState,
    ListPosition,
    changed_row,
    preferred_row,
)

FILES = [
    {"name": "same", "encrypted": True},
    {"name": "left", "local_only": True},
    {"name": "right", "local_exists": False, "encrypted": True},
    {"name": "ahead", "changed": True, "change_type": "ahead"},
    {"name": "behind", "changed": True, "change_type": "behind"},
    {"name": "mtime-tie", "changed": True},
]


@pytest.mark.parametrize(
    ("state", "matches"),
    [
        (FileState.ALL, [0, 1, 2, 3, 4, 5]),
        (FileState.MODIFIED, [3, 4, 5]),
        (FileState.LOCAL_ONLY, [1]),
        (FileState.BACKUP_ONLY, [2]),
        (FileState.IDENTICAL, [0]),
        (FileState.LOCAL_NEWER, [3]),
        (FileState.BACKUP_NEWER, [4]),
        (FileState.ENCRYPTED, [0, 2]),
    ],
)
def test_status_and_changed_filter(state: FileState, matches: list[int]) -> None:
    """Only changed files survive the additional changed-only predicate."""
    assert [i for i, f in enumerate(FILES) if state.matches(f)] == matches
    assert [i for i, f in enumerate(FILES) if state.matches(f, changed_only=True)] == [
        i for i in matches if i
    ]


def test_filter_cycle() -> None:
    """Visit all states and return to the unfiltered view."""
    state = FileState.ALL
    for expected in FileState:
        assert state == expected
        state = state.next_filter()
    assert state == FileState.ALL


def test_jump_in_grouped_order() -> None:
    """Skip structural and unchanged rows, wrapping both ways."""
    rows = [None, FILES[3], FILES[0], None, None, FILES[2], None]
    assert changed_row(rows, None, 1) == 1
    assert changed_row(rows, None, -1) == 5
    assert changed_row(rows, 1, 1) == 5
    assert changed_row(rows, 5, 1) == 1
    assert changed_row(rows, 1, -1) == 5
    assert changed_row([None, FILES[0]], 1, -1) is None
    assert changed_row([], None, 1) is None


def test_path_and_bookmark_priority() -> None:
    """Follow paths, recover a machine bookmark or fall back to the nearest file."""
    saved = ListPosition("right", "right.enc", 1, 0)
    rows = [None, FILES[0], FILES[2], {**FILES[2], "backup_name": "right.enc"}]
    assert preferred_row(rows, "same", saved) == 1
    assert preferred_row(rows, "missing", saved) == 3
    assert preferred_row(rows[:2], None, saved) == 1
    assert preferred_row(rows, None, None) == 1
    assert preferred_row([], "same", saved) is None


def test_view_preference_persists_only_valid_tabs(tmp_path, monkeypatch) -> None:
    """The browser can start even if a saved preference is corrupt."""
    from triton_dotfiles.tui_textual.view_preference import read_mode, remember_mode

    monkeypatch.setenv("HOME", str(tmp_path))
    assert read_mode() == "backup"
    remember_mode("diff")
    remember_mode("unknown")
    assert read_mode() == "diff"
    (tmp_path / ".cache/triton-dotfiles/view-mode").write_bytes(b"\xff")
    assert read_mode() == "backup"
