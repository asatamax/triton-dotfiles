"""Cross-machine lookup uses only the literal paths of the selected file."""

from pathlib import Path

import pytest

from tests.repo_env import make_file_manager, write_file
from triton_dotfiles.tui_textual.adapters.file_adapter import TUIFileAdapter


def _copies(env: dict, name: str, *machines: str):
    adapter = object.__new__(TUIFileAdapter)
    adapter.file_manager = make_file_manager(env, [])
    return adapter.get_machine_copies(
        {"name": name, "local_path": str(env["home"] / name)},
        [{"id": machine} for machine in machines],
    )


def test_machine_metadata(env: dict, monkeypatch) -> None:
    """Metadata lookup never reads the contents of other backups."""
    name = ".config/[test]"
    write_file(env["home"] / name, b"local")
    write_file(env["repo"] / "A" / name, b"first")
    write_file(env["repo"] / "B" / (name + ".enc"), b"encrypted")
    write_file(env["repo"] / "C" / "unrelated", b"other")
    monkeypatch.setattr(Path, "read_bytes", lambda _: pytest.fail("unexpected read"))
    local, a, b, c = _copies(env, name, "A", "B", "C")
    assert local.machine is None and local.size == 5
    assert a.machine == "A" and a.size == 5 and not a.encrypted
    assert b.modified and b.encrypted and b.size == 9
    assert c.reason == "Missing"


def test_ambiguous_and_unsafe_copies(env: dict) -> None:
    """A duplicate backup or an escaping link is not selectable."""
    write_file(env["repo"] / "A" / "file", b"a")
    write_file(env["repo"] / "A" / "file.enc", b"b")
    (env["repo"] / "B").mkdir()
    (env["repo"] / "B" / "file").symlink_to(env["repo"] / "A" / "file")
    local, a, b, c = _copies(env, "file", "A", "B", "../outside")
    assert local.reason == "Missing"
    assert a.reason == "Multiple copies"
    assert b.reason == "Unsafe path"
    assert c.reason == "Unavailable"
    with pytest.raises(ValueError):
        _copies(env, "../file", "A")
