"""Metadata for the same relative file across machine backups."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

from ..utils import destination_violation


@dataclass(frozen=True)
class FileCopy:
    """One physical copy, or the reason it cannot be opened."""

    machine: str | None
    modified: float | None = None
    size: int | None = None
    encrypted: bool = False
    reason: str = ""


def _metadata(path: Path, machine: str | None, encrypted: bool = False) -> FileCopy:
    try:
        info = path.stat()
    except FileNotFoundError:
        return FileCopy(machine, reason="Missing")
    except OSError:
        return FileCopy(machine, reason="Unreadable")
    if not S_ISREG(info.st_mode):
        return FileCopy(machine, reason="Not a file")
    return FileCopy(machine, info.st_mtime, info.st_size, encrypted)


def machine_copies(
    name: str,
    local: Path,
    machines: list[str],
    backup_dir: Callable[[str], Path],
) -> list[FileCopy]:
    """Look up a literal path without scanning targets or decrypting other copies."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("Invalid relative file name")
    rows = [_metadata(local, None)]
    for machine in machines:
        try:
            root = backup_dir(machine)
            plain = root / relative
            encrypted = plain.with_name(plain.name + ".enc")
            paths = [encrypted] if name.endswith(".enc") else [plain, encrypted]
            if any(destination_violation(path, root) for path in paths):
                rows.append(FileCopy(machine, reason="Unsafe path"))
                continue
            copies = [_metadata(path, machine, path == encrypted) for path in paths]
            found = [item for item in copies if item.reason != "Missing"]
            if len(found) > 1:
                rows.append(FileCopy(machine, reason="Multiple copies"))
            else:
                rows.append(found[0] if found else FileCopy(machine, reason="Missing"))
        except (OSError, ValueError):
            rows.append(FileCopy(machine, reason="Unavailable"))
    return rows
