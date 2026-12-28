"""File status predicates and cursor navigation independent of widget lifecycle."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum


class FileState(StrEnum):
    """Filters applied before fuzzy name matching."""

    ALL = "All"
    MODIFIED = "Modified"
    LOCAL_ONLY = "Local only"
    BACKUP_ONLY = "Backup only"
    IDENTICAL = "Identical"
    LOCAL_NEWER = "Local newer"
    BACKUP_NEWER = "Backup newer"
    ENCRYPTED = "Encrypted"

    def next_filter(self) -> "FileState":
        """Cycle in display order."""
        states = list(FileState)
        return states[(states.index(self) + 1) % len(states)]

    def matches(self, file: dict, *, changed_only: bool = False) -> bool:
        """Combine the status with the independent changed-only toggle."""
        state = file_state(file)
        if changed_only and state == FileState.IDENTICAL:
            return False
        if self == FileState.ALL:
            return True
        if self == FileState.ENCRYPTED:
            return bool(file.get("encrypted"))
        if self in (FileState.LOCAL_NEWER, FileState.BACKUP_NEWER):
            direction = "ahead" if self == FileState.LOCAL_NEWER else "behind"
            return state == FileState.MODIFIED and file.get("change_type") == direction
        return self == state


def file_state(file: dict) -> FileState:
    """Classify a row, checking existence before comparison flags."""
    if file.get("local_only"):
        return FileState.LOCAL_ONLY
    if not file.get("local_exists", True):
        return FileState.BACKUP_ONLY
    return FileState.MODIFIED if file.get("changed") else FileState.IDENTICAL


@dataclass(frozen=True)
class ListPosition:
    """Remember the file and its viewport position across list reloads."""

    name: str
    backup_name: str | None
    row: int
    scroll_y: float


def preferred_row(
    rows: Sequence[dict | None], name: str | None, saved: ListPosition | None
) -> int | None:
    """Prefer the requested path, then the machine bookmark, then a nearby file."""
    files = {i: file for i, file in enumerate(rows) if file is not None}
    if not files:
        return None
    for path in (name, saved.name if saved else None):
        if path is None:
            continue
        matches = [i for i, file in files.items() if file["name"] == path]
        if matches:
            if saved and path == saved.name:
                for i in matches:
                    if files[i].get("backup_name") == saved.backup_name:
                        return i
            return matches[0]
    anchor = saved.row if saved else 0
    return min(files, key=lambda i: abs(i - anchor))


def changed_row(
    rows: Sequence[dict | None], current: int | None, step: int
) -> int | None:
    """Find the next or previous changed file in visible order, wrapping once."""
    start = current if current is not None else (-1 if step > 0 else 0)
    for distance in range(1, len(rows) + 1):
        index = (start + step * distance) % len(rows)
        file = rows[index]
        if file is not None and file_state(file) != FileState.IDENTICAL:
            return index
    return None
