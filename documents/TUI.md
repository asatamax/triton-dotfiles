# Triton TUI Guide

Interactive terminal browser for managing dotfiles across machines.

![Triton TUI](triton-tui.png)

## Getting Started

### Launch

```bash
triton          # Launch TUI (default)
triton tui      # Explicit command
triton -S       # Skip startup hooks and auto-pull
```

### Startup Behavior

When TUI starts, two things happen automatically:

1. **Hooks execution** - Configured startup commands run (e.g., `brew bundle dump`)
2. **Auto-pull** - `git pull` fetches latest changes from remote

Use `-S` or `--skip-startup` to skip both. Configure in `config.yml`:

```yaml
config:
  repository:
    auto_pull: false  # Disable auto-pull only
  hooks:
    on_startup:
      - "brew bundle dump --force"
    timeout: 30
```

---

## Workflow Examples

### Example 1: Backup Local Changes (Self Machine)

When viewing your own machine, files with local changes are highlighted in color.

1. **Launch** - `triton`
2. **Check changes** - Colored files indicate local modifications
3. **Backup** - `B` to preview all configured targets, then `r` to run
4. **Commit & Push** - `C` to commit and push to remote

```
[When your machine is selected]
Colored files in the list = local changes exist
  ↓
B (Backup) → C (Commit & Push)
```

### Example 2: Restore from Another Machine

Switch to another machine and pull files you need.

1. **Switch machine** - `m` to select another machine
2. **Review files** - `d` for diff view, `D` for VSCode diff
3. **Select files** - `Space` to check files
4. **Restore** - `R` to preview selected files, then `r` to restore changes

```
m (Select machine) → Review files → Space (Select) → R (Restore)
```

Existing files are automatically backed up to `~/.config/triton/archives/restore/` before restore.

### Example 3: Cleanup Orphaned and Excluded Files

When files deleted locally, or files your config no longer backs up, still exist in the repository (no delete commit):

1. **Select your machine** - `m` to select your own machine
2. **Identify files to remove** - Files that exist in repository but not locally (orphaned), files excluded by the current config (`!` patterns or global blacklist), and stale plaintext/encrypted duplicates
3. **Cleanup** - Command palette (`Ctrl+P`) → "Repository Cleanup"
4. **Commit** - `C` to commit the deletion

### Example 4: Archive Management

Archives accumulate with each restore operation. Clean up periodically:

```bash
triton archive list              # List archives
triton archive show <timestamp>  # Show specific archive contents
triton archive clean             # Delete old archives
triton archive clean --keep 5    # Keep only latest 5 archives
```

---

## Key Bindings

### Navigation

| Key | Action |
|-----|--------|
| `↑` / `↓` | Move cursor |
| `Space` | Toggle file selection |
| `>` | Expand selection to parent directory (press repeatedly to widen) |
| `<` | Shrink expanded selection back toward the cursor file |
| `A` | Deselect all files |
| `m` | Switch machine |
| `M` | Compare this path across machines |
| `f` | Cycle the status filter |
| `{` / `}` | Previous / next changed file in the visible list |
| `[` / `]` | Previous / next change in the displayed Diff |
| `/` | Search files (incremental) |
| `?` | Show help |
| `q` | Quit |

### Reviewing changes

`f` cycles through All, Modified, Local only, Backup only, Identical, Local newer,
Backup newer and Encrypted. The filter combines with fuzzy search and `.`
(changed files only). Turn off `.` to see identical files. Modified includes
content differences even when the timestamps are too close to determine order.

A refresh keeps the search query and follows the highlighted path. Each machine
has its own cursor and scroll position during the session. Switching machines
prefers the same path when visible. Reloading clears checked files.
The last preview tab is stored in `~/.cache/triton-dotfiles/view-mode`.

`M` shows the local file and each machine's stored size and modification time.
Encrypted sizes include encryption overhead. Enter switches to the chosen machine,
clears filters and opens the Diff for that path. Esc cancels. Missing, unsafe
or ambiguous copies cannot be selected.

### Display Modes

| Key | Mode | Description |
|-----|------|-------------|
| `b` / `1` | Backup | Repository file content |
| `l` / `2` | Local | Local file content |
| `d` / `3` | Diff | Restore diff when both copies exist. Local-only and backup-only files show every content line as `+` |
| `i` / `4` | Info | File details and sync status |
| `s` / `5` | Split | Side-by-side comparison |
| `w` | - | Toggle word wrap (horizontal scroll when off) |

The Diff tab labels one-sided previews as `local only` or `backup only`.
An empty file appears as `(empty file)`. When both copies exist, `+` marks lines
a restore would add and `-` marks lines it would remove. The preview displays
up to 1,000 diff lines, including headers.

### Actions

| Key | Action |
|-----|--------|
| `B` | Preview all configured targets (local → repository) |
| `R` | Preview selected files (repository → local) |
| `x` | Export file to specified location |
| `C` | Git commit and push |
| `P` | Git pull |
| `Ctrl+R` | Refresh data |

### Operation previews

`R` previews the checked files or the highlighted file if nothing is checked.
The report shows additions and removals for text files and flags newer local
files. Only exact selected backup paths marked Create or Overwrite are restored.
Identical and unavailable files are skipped.

`B` previews the local machine's full configured backup, regardless of the
machine displayed or the checked files. The report includes stale copies to
remove. Both previews start with Close focused. Press `r` to apply changes
or Esc to cancel. Confirmation checks file metadata against the preview. If a file changes,
preview again. Backup scans again and skips unreviewed new paths. Protected
local paths, including the configured encryption key, cannot be restored here.

### VSCode Integration

| Key | Action |
|-----|--------|
| `D` | Open diff in VSCode/Cursor/Windsurf |
| `E` | Edit local file in VSCode/Cursor/Windsurf |

### Clipboard / Select Mode

| Key | Action |
|-----|--------|
| `c` | Copy active tab content (or selection in select mode) to clipboard |
| `y` | Same as `c` (vim-style yank) |
| `v` | Enter select mode (preview becomes a selectable TextArea) |
| `ESC` | Exit select mode and return to rich preview |

Select mode swaps the rich preview for a read-only TextArea so the user can mouse-select text. Available on Backup / Local / Diff tabs. Encrypted files are handled in-memory; nothing is written to disk. Select mode is per-file and resets automatically on file or tab switch.

### Other

| Key | Action |
|-----|--------|
| `Ctrl+P` | Command palette |
| `F` | Show in Finder (macOS) |
| `t` | Toggle left pane |
| `-` | Group files by target |
| `.` | Show changed files only |

---

## Command Palette

`Ctrl+P` opens the command palette with fuzzy search:

- **Backup** - Preview all configured targets
- **Restore Files** - Restore selected files
- **Export Files** - Export to specified location
- **Git Pull** - Pull latest changes
- **Git Commit Push** - Commit and push changes
- **Select Machine** - Switch to another machine
- **Repository Cleanup** - Remove orphaned and excluded files
- **VSCode Diff** - Open diff in external editor
- **Edit in VSCode** - Edit local file
- **Show in Finder** - Reveal in Finder (macOS)
- **Change Theme** - Switch UI theme
- **Show Help** - Display key bindings

---

## File Status Indicators

### Colors

- **Highlighted/colored** - File has local changes (differs from repository)
- **Normal** - File matches repository version

### Icons

| Icon | Meaning |
|------|---------|
| Lock icon | Encrypted file |
| Document icon | Normal file |

### Selection

- `[x]` marker - File selected for batch operations
- `[ ]` marker - File not selected
- `Space` toggles the highlighted file, `A` deselects all

### Repository Drift Indicator

The status bar (bottom) shows a persistent warning while the repository is
out of sync. It disappears only when everything is committed, pushed, and
up to date:

| Indicator | Meaning | Resolution |
|-----------|---------|------------|
| `● N uncommitted` | Repository has uncommitted changes (e.g. after backup) | Press `C` to commit & push |
| `↑N unpushed` | Local commits not pushed to remote | Press `C` to commit & push |
| `↓N behind` | Remote has newer commits | Press `P` to pull |

In a sync tool, drift is the real risk: a dirty repository blocks startup
auto-pull, and unpushed commits invite conflicts between machines. The
indicator keeps that state visible so you can complete the sync at any time.

---

## Search and Filter

Press `/` to open incremental search:

- Type to filter files by path
- Results update as you type
- Press `Enter` to confirm, `Escape` to cancel

This is useful for:
- Finding specific files in large backups
- Confirming which files are included in backup targets

---

## Configuration

TUI settings in `config.yml`:

```yaml
config:
  tui:
    theme: "nord"           # nord, gruvbox, textual-dark
    hide_system_files: true # Hide .DS_Store, Thumbs.db, etc.
```

See [CONFIGURATION.md](CONFIGURATION.md) for full reference.

---

## Tips

### Checking Backup Targets

TUI doubles as a way to verify what files are included in your backup configuration. Use `/` to search and confirm expected files are present.

### Supported Editors

VSCode integration works with:
- VS Code (`code`)
- VS Code Insiders (`code-insiders`)
- Cursor (`cursor`)
- Windsurf (`windsurf`)

The first available editor is used.

### Machine Detection

Your current machine is automatically detected and highlighted. VPN connections that change hostname are handled gracefully.

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| TUI won't start | Check terminal supports UTF-8 |
| No machines found | Run `triton backup` first |
| Diff not showing | Check for identical files, read errors or a missing decryption key |
| Keys not working | Terminal may not support raw mode |
| Display issues | Try wider terminal (120+ columns) |

---

## Related Documentation

- [README.md](README.md) - Quick start
- [CONFIGURATION.md](CONFIGURATION.md) - Configuration reference
