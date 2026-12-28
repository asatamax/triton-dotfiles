#!/usr/bin/env python3
"""
Restore-semantics direction tests for generate_local_backup_diff.

The diff must always answer "what happens to the local file if this
backup is restored": lines added by restore are "+", lines removed
are "-", regardless of which machine's backup is being viewed.
"""

from pathlib import Path

from triton_dotfiles.managers.file_comparison_manager import FileComparisonManager


def _generate(tmp_path: Path, local_text: str, backup_text: str) -> list[str]:
    local_file = tmp_path / "local.zshrc"
    backup_file = tmp_path / "backup.zshrc"
    local_file.write_text(local_text)
    backup_file.write_text(backup_text)

    manager = FileComparisonManager()
    result = manager.generate_local_backup_diff(
        local_file, backup_file, encrypted=False, display_name=".zshrc"
    )
    assert "error" not in result
    return result["diff_lines"]


def test_line_only_in_backup_is_shown_as_added(tmp_path: Path):
    """A line restore would add to local must appear as '+'."""
    diff_lines = _generate(
        tmp_path,
        local_text="alias a='1'\n",
        backup_text="alias a='1'\nalias b='2'\n",
    )

    assert "+alias b='2'" in diff_lines
    assert not any(line.startswith("-alias") for line in diff_lines)


def test_line_only_in_local_is_shown_as_removed(tmp_path: Path):
    """A line restore would remove from local must appear as '-'."""
    diff_lines = _generate(
        tmp_path,
        local_text="alias a='1'\nalias b='2'\n",
        backup_text="alias a='1'\n",
    )

    assert "-alias b='2'" in diff_lines
    assert not any(line.startswith("+alias") for line in diff_lines)


def test_headers_label_local_as_current_and_backup_as_result(tmp_path: Path):
    """Headers must present local as the current state and backup as the restore result."""
    diff_lines = _generate(
        tmp_path,
        local_text="old\n",
        backup_text="new\n",
    )

    assert diff_lines[0].startswith("--- local/.zshrc")
    assert diff_lines[1].startswith("+++ backup/.zshrc")


def _preview(tmp_path: Path, *, local_only: bool = False, encryption=None) -> dict:
    """Exercise the adapter without initializing the app or personal settings."""
    from triton_dotfiles.tui_textual.adapters.file_adapter import TUIFileAdapter

    adapter = object.__new__(TUIFileAdapter)
    adapter.file_comparison_manager = FileComparisonManager(encryption)
    return adapter.get_file_diff(
        "machine",
        {
            "name": ".zshrc",
            "local_path": str(tmp_path / "local"),
            "backup_path": None if local_only else str(tmp_path / "backup"),
            "local_exists": local_only,
            "encrypted": encryption is not None,
            "local_only": local_only,
        },
    )


def test_local_only_preview(tmp_path: Path) -> None:
    """A local file slated for encryption is still plaintext."""
    from unittest.mock import Mock

    encryption = Mock()
    (tmp_path / "local").write_text("one\n\n[red]two")
    result = _preview(tmp_path, local_only=True, encryption=encryption)
    encryption.decrypt_file_content.assert_not_called()
    assert result["diff_lines"][:2] == [
        "--- /dev/null",
        "+++ local/.zshrc (local only)",
    ]
    assert result["diff_lines"][3:] == ["+one", "+", "+[red]two"]
    assert result["has_changes"] and result["line_count"] == 6


def test_backup_only_preview(tmp_path: Path) -> None:
    """Missing local content produces additions for the selected backup."""
    (tmp_path / "backup").write_text("one\ntwo\n")
    lines = _preview(tmp_path)["diff_lines"]
    assert lines[:2] == ["--- /dev/null", "+++ backup/.zshrc (backup only)"]
    assert lines[3:] == ["+one", "+two"]


def test_encrypted_backup_only(tmp_path: Path) -> None:
    """Show decrypted additions and never fall back to ciphertext on failure."""
    from unittest.mock import Mock

    (tmp_path / "backup").write_text("ciphertext")
    encryption = Mock()
    encryption.decrypt_file_content.return_value = b"plain\n"
    assert _preview(tmp_path, encryption=encryption)["diff_lines"][3:] == ["+plain"]
    encryption.decrypt_file_content.side_effect = ValueError("bad key")
    result = _preview(tmp_path, encryption=encryption)
    assert "Error decrypting" in result["error"]
    assert "ciphertext" not in str(result)


def test_missing_empty_and_identical_files(tmp_path: Path) -> None:
    """Distinguish stale entries, one empty file and two equal files."""
    assert "error" in _preview(tmp_path)
    (tmp_path / "local").touch()
    result = _preview(tmp_path)
    assert result["local_exists"]
    assert result["has_changes"] and "empty" in result["diff_lines"][-1]
    (tmp_path / "backup").touch()
    assert not _preview(tmp_path)["has_changes"]


def test_diff_shows_line_ending_changes(tmp_path: Path) -> None:
    """Line endings that would be overwritten are visible in Diff."""
    lines = _generate(tmp_path, "text\n", "text")
    assert lines[-3:] == ["-text", "+text", "\\ No newline at end of file"]
    assert "-text [CRLF]" in _generate(tmp_path, "text\r\n", "text\n")
