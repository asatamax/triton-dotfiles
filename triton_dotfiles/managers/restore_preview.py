"""Read-only planning for restoring an explicit set of repository files."""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING

from .preview_state import PreviewState
from ..utils import destination_violation, is_within_directory

if TYPE_CHECKING:
    from .file_manager import FileManager


def restore_pair(file_manager: FileManager, root: Path, name: str) -> tuple[Path, Path]:
    """Validate a literal repository path and return its source and home destination."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("Invalid backup path")
    source = root / relative
    if destination_violation(source, root) or not source.is_file():
        raise ValueError("Missing or unsafe backup file")
    local = Path.home() / (
        relative.with_suffix("") if source.suffix == ".enc" else relative
    )
    if not is_within_directory(local, Path.home()) or destination_violation(
        local, Path.home()
    ):
        raise ValueError("Unsafe local destination")
    if file_manager.is_system_protected_path(local):
        raise ValueError("Protected local destination")
    return source, local


def exact_backup_path(
    file_manager: FileManager, machine_id: str, file_info: dict
) -> str:
    """Return the literal repository path, including any encryption suffix."""
    if not file_info.get("backup_path"):
        raise ValueError("No backup")
    root = file_manager.get_backup_dir(machine_id)
    relative = Path(file_info["backup_path"]).relative_to(root)
    source, local = restore_pair(file_manager, root, str(relative))
    if "restore_state" in file_info:
        file_info["restore_state"].verify(source, local)
    if local != Path.home() / file_info["name"]:
        raise ValueError("Backup does not match the selected file")
    return str(relative)


@dataclass
class RestorePreview:
    """Files grouped by the effect of restoring the selected repository entries."""

    create: list[dict] = field(default_factory=list)
    overwrite: list[dict] = field(default_factory=list)
    identical: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    changes: list[tuple[str, str, str]] = field(default_factory=list)


def _line_counts(before: bytes, after: bytes) -> str:
    """Count modified lines as one removal and one addition, retaining line endings."""
    if b"\x00" in before or b"\x00" in after:
        return "binary"
    old = before.splitlines(keepends=True)
    new = after.splitlines(keepends=True)
    matched = sum(
        block.size for block in SequenceMatcher(None, old, new).get_matching_blocks()
    )
    return f"+{len(new) - matched} -{len(old) - matched}"


def build_restore_preview(
    file_manager: FileManager, machine_id: str, files: list[dict]
) -> RestorePreview:
    """Compare exact selected files in memory without creating an archive or writing."""
    preview = RestorePreview()
    seen = set()
    for info in files:
        name = info["name"]
        if name in seen:
            raise ValueError(f"Multiple backups selected for {name}. Select one copy.")
        seen.add(name)
        try:
            exact_backup_path(file_manager, machine_id, info)
            source = Path(info["backup_path"])
            local = Path.home() / name
            snapshot = PreviewState()
            snapshot.capture(source, local)
            pending = dict(info, restore_state=snapshot)
            if source.suffix == ".enc":
                if not file_manager.encryption_manager:
                    raise ValueError("No decryption key")
                try:
                    content = file_manager.encryption_manager.decrypt_file_content(
                        source
                    )
                except Exception as exc:  # noqa: BLE001 - the decryption API raises plain Exception
                    preview.unavailable.append(f"{name}  ({exc})")
                    continue
            else:
                content = source.read_bytes()
            try:
                metadata = local.stat()
                current = local.read_bytes()
            except FileNotFoundError:
                metadata = None
                current = b""
            if metadata and current == content:
                preview.identical.append(name)
                continue
            newer = metadata and metadata.st_mtime_ns > source.stat().st_mtime_ns
            counts = _line_counts(current, content)
            if metadata:
                preview.overwrite.append(pending)
                warning = "  ! Local is newer" if newer else ""
                preview.changes.append(
                    (
                        "!" if newer else "M",
                        f"{name}  {counts}{warning}",
                        "red" if newer else "yellow",
                    )
                )
            else:
                preview.create.append(pending)
                preview.changes.append(("+", f"{name}  {counts}", "green"))
        except (OSError, ValueError) as exc:
            preview.unavailable.append(f"{name}  ({exc})")
    return preview
