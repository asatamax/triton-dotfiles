"""File metadata captured during a browser operation preview."""

from dataclasses import dataclass, field
from pathlib import Path


def _stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class PreviewState:
    """Bind a confirmation to the paths and file versions shown to the user."""

    entries: dict[tuple[Path, ...], tuple] = field(default_factory=dict)

    def capture(self, *paths: Path) -> None:
        """Include absence so a planned creation cannot silently overwrite."""
        self.entries[paths] = tuple(_stamp(p) for p in paths)

    def verify(self, *paths: Path) -> None:
        """Reject changed files and combinations absent from the preview."""
        if self.entries.get(paths) != tuple(_stamp(p) for p in paths):
            raise ValueError(f"Files changed since preview: {paths[0]}. Preview again.")

    def verify_all(self) -> None:
        """Check the entire selection before the first write."""
        for paths in self.entries:
            self.verify(*paths)
