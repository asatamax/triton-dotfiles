"""Remember only the active preview tab between browser sessions."""

from pathlib import Path
from tempfile import NamedTemporaryFile

_MODES = {"backup", "local", "diff", "info", "split"}


def _location() -> Path:
    return Path.home() / ".cache" / "triton-dotfiles" / "view-mode"


def read_mode() -> str:
    """Fall back to Backup when the local preference is unavailable."""
    try:
        mode = _location().read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "backup"
    return mode if mode in _MODES else "backup"


def remember_mode(mode: str) -> None:
    """Save a tab identifier atomically without persisting file information."""
    if mode not in _MODES or mode == read_mode():
        return
    path = _location()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
            stream.write(mode)
        Path(stream.name).replace(path)
    except OSError:
        pass
