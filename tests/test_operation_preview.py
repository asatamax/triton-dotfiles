"""Operation plans against isolated repository files and real selection adapters."""

import os

import pytest

from tests.repo_env import MACHINE, make_file_manager, place, write_file
from triton_dotfiles.tui_textual.adapters.file_adapter import TUIFileAdapter


def _adapter(env: dict) -> TUIFileAdapter:
    adapter = object.__new__(TUIFileAdapter)
    adapter.file_manager = make_file_manager(env, [])
    return adapter


def _entry(env: dict, path: str) -> dict:
    return {
        "name": path.removesuffix(".enc"),
        "backup_path": str(env["backup_dir"] / path),
    }


def test_restore_preview_is_read_only_and_restores_only_exact_paths(env: dict) -> None:
    """An exact dotfile selection must not restore related or nested names."""
    adapter = _adapter(env)
    place(env, ".zshrc", content=b"same\nnew\nmore\n")
    place(env, None, "nested/.zshrc")
    place(env, None, ".zshrc.old")
    place(env, "same")
    place(env, None, "new")
    write_file(env["home"] / ".zshrc", b"same\nold\n")
    os.utime(env["backup_dir"] / ".zshrc", (1, 1))
    files = [_entry(env, p) for p in (".zshrc", "same", "new", "missing")]
    files.append({"name": "local-only", "backup_path": None})

    plan = adapter.preview_restore(MACHINE, files)
    assert [f["name"] for f in plan.create] == ["new"]
    assert [f["name"] for f in plan.overwrite] == [".zshrc"]
    assert plan.identical == ["same"]
    assert len(plan.unavailable) == 2
    assert "+2 -1" in plan.changes[0][1]
    assert "Local is newer" in plan.changes[0][1]
    assert (env["home"] / ".zshrc").read_bytes() == b"same\nold\n"
    assert not (env["home"] / "new").exists()
    assert not (env["tmp"] / "triton" / "archives").exists()

    result = adapter.restore_files(MACHINE, plan.create + plan.overwrite)
    assert result["success"]
    assert (env["home"] / ".zshrc").read_bytes() == b"same\nnew\nmore\n"
    assert (env["home"] / "new").read_bytes() == b"data"
    assert not (env["home"] / "nested").exists()
    assert not (env["home"] / ".zshrc.old").exists()


def test_exact_restore_rejects_empty_or_unsafe_selection(env: dict) -> None:
    """An invalid selection never falls back to restoring the entire machine."""
    adapter = _adapter(env)
    place(env, None, "good")
    for invalid in ([], ["../other"], ["/etc/hosts"], ["good", "missing"]):
        with pytest.raises(ValueError):
            adapter.file_manager.restore_specific_files(MACHINE, invalid, exact=True)
    assert not (env["home"] / "good").exists()


def test_preview_uses_raw_content_and_skips_unreadable_backups(env: dict) -> None:
    """A newline-only change is an overwrite, not a no-op."""
    adapter = _adapter(env)
    place(env, "file", content=b"text")
    write_file(env["home"] / "file", b"text\n")
    place(env, None, "key.enc")
    plan = adapter.preview_restore(
        MACHINE, [_entry(env, "file"), _entry(env, "key.enc")]
    )
    assert len(plan.overwrite) == 1
    assert "+1 -1" in plan.changes[0][1]
    assert len(plan.unavailable) == 1
    assert not plan.create


def test_backup_preview_disambiguates_target_relative_names(env: dict) -> None:
    """Show exact repository destinations even when targets share a basename."""
    targets = [
        {"path": str(env["home"] / p), "files": ["config"]} for p in ("a", "b", "c")
    ]
    manager = make_file_manager(env, targets)
    place(env, "a/config")
    place(env, "b/config")
    write_file(env["home"] / "b/config", b"updated")
    write_file(env["home"] / "c/config", b"created")
    result = manager.backup_files(MACHINE, dry_run=True)
    assert result["unchanged_paths"] == ["a/config"]
    assert result["updated_paths"] == ["b/config"]
    assert result["created_paths"] == ["c/config"]
    assert not (env["backup_dir"] / "c/config").exists()
    assert (env["backup_dir"] / "b/config").read_bytes() == b"data"


def test_restore_aborts_if_create_would_overwrite(env: dict) -> None:
    """Do not apply a stale preview to a newly created destination."""
    adapter = _adapter(env)
    place(env, None, "file")
    plan = adapter.preview_restore(MACHINE, [_entry(env, "file")])
    write_file(env["home"] / "file", b"new")
    result = adapter.restore_file(MACHINE, plan.create[0])
    assert not result["success"]
    assert (env["home"] / "file").read_bytes() == b"new"


def test_restore_protects_local_key(env: dict) -> None:
    """Reject protected destinations during preview and exact execution."""
    adapter = _adapter(env)
    place(env, "custom-key")
    adapter.file_manager.protected_key_file = (env["home"] / "custom-key").resolve()
    plan = adapter.preview_restore(MACHINE, [_entry(env, "custom-key")])
    assert len(plan.unavailable) == 1
    with pytest.raises(ValueError, match="Protected"):
        adapter.file_manager.restore_specific_files(MACHINE, ["custom-key"], exact=True)


def test_backup_revalidates_preview(env: dict) -> None:
    """Neither an unexpected overwrite nor an additional file is authorized."""
    adapter = _adapter(env)
    targets = [{"path": str(env["home"]), "files": ["config*"]}]
    adapter.file_manager = make_file_manager(env, targets)
    write_file(env["home"] / "config", b"local")
    preview = adapter.backup_files_to_repository(MACHINE, dry_run=True)
    write_file(env["backup_dir"] / "config", b"external")
    result = adapter.backup_files_to_repository(
        MACHINE, preview_state=preview["preview_state"]
    )
    assert not result["success"]
    assert (env["backup_dir"] / "config").read_bytes() == b"external"
    preview = adapter.backup_files_to_repository(MACHINE, dry_run=True)
    write_file(env["home"] / "config2", b"unreviewed")
    result = adapter.backup_files_to_repository(
        MACHINE, preview_state=preview["preview_state"]
    )
    assert result["status"] == "partial"
    assert (env["backup_dir"] / "config").read_bytes() == b"local"
    assert not (env["backup_dir"] / "config2").exists()


def test_overlapping_targets_share_one_preview_operation(env: dict) -> None:
    """The first copy must not invalidate a duplicate of the same operation."""
    adapter = _adapter(env)
    targets = [
        {"path": str(env["home"]), "files": [".app/config"]},
        {"path": str(env["home"] / ".app"), "files": ["config"]},
    ]
    adapter.file_manager = make_file_manager(env, targets)
    write_file(env["home"] / ".app/config", b"local")
    preview = adapter.backup_files_to_repository(MACHINE, dry_run=True)
    result = adapter.backup_files_to_repository(
        MACHINE, preview_state=preview["preview_state"]
    )
    assert result["success"]
    assert preview["result"]["created_paths"] == [".app/config"]
    assert result["result"]["created_paths"] == [".app/config"]
