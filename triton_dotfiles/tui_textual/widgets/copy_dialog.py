"""File-oriented machine selector."""

from datetime import datetime
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Label, ListItem, ListView

from ...managers.machine_copies import FileCopy
from .dialogs import BaseDialog


def _label(row: FileCopy, width: int) -> Text:
    name = row.machine if row.machine is not None else "Local"
    text = Text(f"{name:<{width}}  ", style="bold" if not row.machine else "")
    if row.modified is None or row.size is None:
        text.append(row.reason, style="dim")
    else:
        stamp = datetime.fromtimestamp(row.modified).strftime("%Y-%m-%d %H:%M")
        text.append(f"{stamp}  {row.size:>10,} B")
        if row.encrypted:
            text.append("  encrypted", style="cyan")
    return text


class CopyDialog(BaseDialog):
    """Show local metadata and choose a backup for the Diff tab."""

    BINDINGS: ClassVar[list[Binding]] = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CopyDialog .dialog-container { width: 90%; max-width: 100; height: 75%; }
    CopyDialog ListView { height: 1fr; margin: 1 0; border: solid $primary; }
    CopyDialog ListItem { height: auto; }
    """

    def __init__(self, name: str, copies: list[FileCopy], current: str) -> None:
        super().__init__()
        self.name_label = name
        self.copies = copies
        self.current = current

    def compose(self) -> ComposeResult:
        """Keep the local reference visible above the scrollable backups."""
        width = max(10, *(len(row.machine or "") for row in self.copies))
        rows = self.copies[1:]
        index = next(
            (i for i, row in enumerate(rows) if row.machine == self.current), 0
        )
        with Vertical(classes="dialog-container"):
            yield Label(Text(self.name_label, style="bold cyan"))
            yield Label(_label(self.copies[0], width))
            yield ListView(
                *(ListItem(Label(_label(row, width))) for row in rows),
                initial_index=index,
            )
            yield Label("Enter: switch machine and open Diff    Esc: cancel")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Only open an unambiguous backup file."""
        row = self.copies[event.index + 1]
        if row.reason:
            self.notify(row.reason, severity="warning")
            return
        self.dismiss(row.machine)

    def action_cancel(self) -> None:
        """Leave the browser selection untouched."""
        self.dismiss(None)
