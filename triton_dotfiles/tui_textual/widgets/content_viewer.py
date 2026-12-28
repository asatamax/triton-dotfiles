"""
Content viewer widget for the Textual TUI
"""

from textual.widgets import Static, TabbedContent, TabPane, TextArea
from textual.containers import ScrollableContainer, Vertical, Horizontal
from textual.content import Content
from textual.message import Message
from textual.reactive import reactive
from textual.app import ComposeResult
from rich.syntax import Syntax
from rich.text import Text
from typing import Dict, Optional

from ..view_preference import read_mode, remember_mode
from ..diff_navigation import hunk_positions, next_hunk
from ..constants import (
    MAX_PREVIEW_LINES,
    MAX_DIFF_LINES,
    BINARY_SAMPLE_SIZE,
    BINARY_CONTROL_CHAR_THRESHOLD,
    HEX_PREVIEW_MAX_SIZE,
    HEX_PREVIEW_BYTES,
    HEX_LINE_WIDTH,
)


class ViewModeChanged(Message):
    """表示モード変更時のメッセージ"""

    def __init__(self, mode: str):
        self.mode = mode  # diff, backup, info
        super().__init__()


def _is_binary_content(
    content_bytes: bytes, sample_size: int = BINARY_SAMPLE_SIZE
) -> bool:
    """ファイル内容がバイナリかどうかを判定

    Args:
        content_bytes: ファイルの内容（バイト）
        sample_size: 検査するバイト数

    Returns:
        bool: バイナリファイルの場合True
    """
    if not content_bytes:
        return False

    # 検査するサンプルサイズを制限
    sample = content_bytes[:sample_size]

    # null文字があればバイナリ
    if b"\x00" in sample:
        return True

    # 制御文字の比率をチェック（印刷可能文字以外）
    control_chars = 0
    total_chars = len(sample)

    for byte in sample:
        # 印刷可能文字、改行、タブ、復帰文字以外は制御文字
        if byte < 32 and byte not in (9, 10, 13):  # \t, \n, \r
            control_chars += 1

    # 制御文字がしきい値以上ならバイナリと判定
    return (
        (control_chars / total_chars) > BINARY_CONTROL_CHAR_THRESHOLD
        if total_chars > 0
        else False
    )


class ContentViewer(Vertical):
    """右ペインのタブ付きコンテンツビューアー"""

    DEFAULT_CSS = """
    ContentViewer {
        border: solid $primary;
        height: 1fr;
        width: 1fr;
        padding: 0;
        layout: vertical;
    }
    
    /* TabbedContentコンテナ */
    ContentViewer TabbedContent {
        height: 1fr;
        width: 1fr;
    }
    
    /* タブヘッダーの高さを調整 */
    ContentViewer TabbedContent > Tabs {
        height: 3;
        min-height: 3;
        max-height: 3;
        dock: top;
    }
    
    /* 各タブの表示 */
    ContentViewer TabbedContent Tab {
        min-width: 8;
        padding: 0 1;
    }
    
    /* アクティブタブの明確な表示 */
    ContentViewer TabbedContent Tab.-active {
        background: $primary;
        color: $text;
        text-style: bold;
    }
    
    /* ホバー効果 */
    ContentViewer TabbedContent Tab:hover {
        background: $accent;
    }
    
    /* タブコンテンツエリア */
    ContentViewer TabbedContent > ContentSwitcher {
        padding: 1;
        scrollbar-gutter: stable;
        height: 1fr;
        width: 1fr;
    }
    
    /* スクロール可能コンテナ */
    ContentViewer ScrollableContainer {
        width: 1fr;
        height: 1fr;
        scrollbar-gutter: stable;
    }
    
    ContentViewer ScrollableContainer > Static {
        width: 1fr;
        padding: 1;
        height: auto;
    }
    
    /* Split view specific styles */
    #split-horizontal {
        layout: horizontal;
        height: 1fr;
        width: 1fr;
    }
    
    .split-left {
        width: 1fr;
        border-right: solid $primary;
    }
    
    .split-right {
        width: 1fr;
    }
    
    .split-left ScrollableContainer,
    .split-right ScrollableContainer {
        height: 1fr;
        width: 1fr;
    }

    /* Select mode: TextArea overlay for mouse text selection */
    ContentViewer .select-area {
        height: 1fr;
        width: 1fr;
    }

    ContentViewer .hidden {
        display: none;
    }
    """

    # Tabs that support entering "select mode" (TextArea-based selectable view).
    # Info tab is information-only; Split tab has dual panes and is out of scope.
    SELECT_MODE_TABS = ("backup", "local", "diff")

    select_mode: reactive[bool] = reactive(False)

    def __init__(self):
        super().__init__()
        self.current_file: Optional[Dict] = None
        self.current_machine: str = ""
        self.file_adapter = None
        self._tabbed_content: Optional[TabbedContent] = None
        self.word_wrap: bool = True
        self._split_sync_guard: bool = False
        self._diff_text: Text | None = None
        self._last_hunk: tuple[int, int] | None = None

    def compose(self) -> ComposeResult:
        """タブ構成の定義"""
        with TabbedContent(initial=read_mode(), id="main-tabs"):
            with TabPane("Backup", id="backup"):
                yield ScrollableContainer(
                    Static("Select a file to view backup content", id="backup-display"),
                    id="backup-container",
                )
                yield TextArea(
                    "",
                    id="backup-textarea",
                    read_only=True,
                    show_line_numbers=True,
                    classes="select-area hidden",
                )

            with TabPane("Local", id="local"):
                yield ScrollableContainer(
                    Static("Select a file to view local content", id="local-display"),
                    id="local-container",
                )
                yield TextArea(
                    "",
                    id="local-textarea",
                    read_only=True,
                    show_line_numbers=True,
                    classes="select-area hidden",
                )

            with TabPane("Diff", id="diff"):
                yield ScrollableContainer(
                    Static("Select a file to view diff", id="diff-display"),
                    id="diff-container",
                )
                yield TextArea(
                    "",
                    id="diff-textarea",
                    read_only=True,
                    show_line_numbers=True,
                    classes="select-area hidden",
                )

            with TabPane("Info", id="info"):
                yield ScrollableContainer(
                    Static("Select a file to view info", id="info-display"),
                    id="info-container",
                )

            with TabPane("Split", id="split"):
                with Horizontal(id="split-horizontal"):
                    with Vertical(classes="split-left"):
                        yield ScrollableContainer(
                            Static(
                                "Local content will appear here",
                                id="split-local-display",
                            ),
                            id="split-local-container",
                        )
                    with Vertical(classes="split-right"):
                        yield ScrollableContainer(
                            Static(
                                "Backup content will appear here",
                                id="split-backup-display",
                            ),
                            id="split-backup-container",
                        )

    # wrap切り替え対象の表示ウィジェット（Infoタブは常に折り返しで問題ない）
    WRAPPABLE_DISPLAY_IDS = (
        "backup-display",
        "local-display",
        "diff-display",
        "split-local-display",
        "split-backup-display",
    )

    def on_mount(self) -> None:
        """Splitビューの左右スクロールを同期させる"""

        def make_sync_callback(target: ScrollableContainer, attr: str):
            # watch()はコールバックの引数個数を検査するため、
            # デフォルト引数なしの1引数クロージャである必要がある
            def on_scroll_changed(value: float) -> None:
                self._sync_split_scroll(target, attr, value)

            return on_scroll_changed

        try:
            left = self.query_one("#split-local-container", ScrollableContainer)
            right = self.query_one("#split-backup-container", ScrollableContainer)
            for attr in ("scroll_y", "scroll_x"):
                self.watch(left, attr, make_sync_callback(right, attr), init=False)
                self.watch(right, attr, make_sync_callback(left, attr), init=False)
        except Exception as e:
            self.log.error(f"Failed to set up split scroll sync: {e}")

    def _sync_split_scroll(self, target, attr: str, value: float) -> None:
        """片側のスクロールを反対側へ反映（再帰防止ガード付き）"""
        if self._split_sync_guard:
            return
        self._split_sync_guard = True
        try:
            setattr(target, attr, value)
        finally:
            self._split_sync_guard = False

    def set_file_adapter(self, adapter):
        """file_adapterを設定"""
        self.file_adapter = adapter

    def toggle_word_wrap(self) -> None:
        """Word wrapを切り替え（OFF時は横スクロールで全文を確認できる）"""
        self.word_wrap = not self.word_wrap
        self._apply_wrap_width()
        if self.current_file:
            self._update_active_tab_content()
        state = "on" if self.word_wrap else "off (scroll horizontally)"
        self.app.notify(f"Word wrap: {state}")

    def _apply_wrap_width(self) -> None:
        """wrap状態に応じて表示幅を切り替え

        wrap OFF時はwidth:autoにすることでStaticの仮想幅がコンテンツの
        最長行に追従し、ScrollableContainerの横スクロールが有効になる。
        """
        width = "1fr" if self.word_wrap else "auto"
        for display_id in self.WRAPPABLE_DISPLAY_IDS:
            try:
                self.query_one(f"#{display_id}", Static).styles.width = width
            except Exception:
                pass

    def set_view_mode(self, mode: str):
        """表示モードを設定（キーボードショートカット連動）"""
        mode_mapping = {
            "local": "local",
            "backup": "backup",
            "diff": "diff",
            "info": "info",
            "split": "split",
        }

        if mode in mode_mapping:
            try:
                tabs = self.query_one("#main-tabs", TabbedContent)
                tabs.active = mode_mapping[mode]
                if self.current_file:
                    self._update_active_tab_content()
                self.post_message(ViewModeChanged(mode))
            except Exception:
                # TabbedContentがまだ初期化されていない場合は後で処理
                self.call_later(self._delayed_set_view_mode, mode)

    def _delayed_set_view_mode(self, mode: str):
        """遅延実行による表示モード設定"""
        mode_mapping = {
            "local": "local",
            "backup": "backup",
            "diff": "diff",
            "info": "info",
            "split": "split",
        }

        if mode in mode_mapping:
            try:
                tabs = self.query_one("#main-tabs", TabbedContent)
                tabs.active = mode_mapping[mode]
                if self.current_file:
                    self._update_active_tab_content()
                self.post_message(ViewModeChanged(mode))
            except Exception as e:
                self.log.error(f"Failed to set view mode '{mode}': {e}")

    def clear_content(self) -> None:
        """ファイル未選択の状態に戻す

        マシン切替やデータ再読み込みでハイライトが外れた際に、
        切替前のファイル内容・差分が残骸として表示され続けるのを防ぐ。
        """
        self.select_mode = False
        self.current_file = None
        self._diff_text = None
        placeholders = {
            "#backup-display": "Select a file to view backup content",
            "#local-display": "Select a file to view local content",
            "#diff-display": "Select a file to view diff",
            "#info-display": "Select a file to view info",
            "#split-local-display": "",
            "#split-backup-display": "",
        }
        for widget_id, placeholder in placeholders.items():
            try:
                self.query_one(widget_id, Static).update(placeholder)
            except Exception:
                pass

    def update_content(self, file_info: Dict, machine_id: str):
        """コンテンツを更新（全タブ対応）"""
        # Select mode is a per-file transient state; reset on file switch.
        if self.select_mode:
            self.select_mode = False

        self._diff_text = None
        self.current_file = file_info
        self.current_machine = machine_id

        if not self.file_adapter:
            self._show_error_in_tab(self.active, "File adapter not initialized")
            return

        # 全タブのスクロール位置をトップにリセット
        self._reset_all_tab_scroll_positions()

        # 現在アクティブなタブのみ更新
        self._update_active_tab_content()

    def _reset_all_tab_scroll_positions(self):
        """全タブのスクロール位置をトップにリセット"""
        try:
            # 各タブのScrollableContainerを探してスクロール位置をリセット
            container_ids = [
                "backup-container",
                "local-container",
                "diff-container",
                "info-container",
                "split-local-container",
                "split-backup-container",
            ]
            for container_id in container_ids:
                try:
                    # ScrollableContainerを取得
                    scrollable = self.query_one(f"#{container_id}", ScrollableContainer)
                    # スクロール位置をトップにリセット
                    scrollable.scroll_home(animate=False)
                except Exception:
                    # コンテナが見つからない場合は無視
                    pass
        except Exception:
            # エラーが発生した場合は無視
            pass

    def _update_active_tab_content(self):
        """現在アクティブなタブのコンテンツを更新"""
        try:
            tabs = self.query_one("#main-tabs", TabbedContent)
            active_tab = tabs.active

            if active_tab == "local":
                self._show_local_content(self.current_file)
            elif active_tab == "backup":
                self._show_backup(self.current_file, self.current_machine)
            elif active_tab == "diff":
                self._show_diff(self.current_file, self.current_machine)
            elif active_tab == "info":
                self._show_info(self.current_file)
            elif active_tab == "split":
                self._show_split_view(self.current_file, self.current_machine)
        except Exception as e:
            # 起動直後はタブ未初期化で失敗し得るためエラーにはしない
            self.log.debug(f"Tab content update skipped: {e}")

    def on_tabbed_content_tab_activated(
        self, event: TabbedContent.TabActivated
    ) -> None:
        """タブがアクティブになった時の処理"""
        remember_mode(event.tabbed_content.active)
        # Select mode is scoped to a single tab view; reset on tab switch.
        if self.select_mode:
            self.select_mode = False

        # タブが切り替わった時に現在のファイル情報でコンテンツを更新
        if self.current_file:
            self._update_active_tab_content()

    def _show_diff(self, file_info: Dict, machine_id: str):
        """差分表示"""
        self._diff_text = None
        self._last_hunk = None
        try:
            diff_data = self.file_adapter.get_file_diff(machine_id, file_info)
            content_widget = self.query_one("#diff-display", Static)

            if not diff_data.get("has_changes", False):
                content = Text("No differences found", style="green")
            else:
                # 差分を表示
                diff_lines = diff_data.get("diff_lines", [])
                content = Text(no_wrap=not self.word_wrap)

                for i, line in enumerate(diff_lines[:MAX_DIFF_LINES]):
                    if i > 0:
                        content.append("\n")
                    formatted_line = self._format_diff_line(line)
                    if isinstance(formatted_line, Text):
                        content.append_text(formatted_line)
                    else:
                        content.append(str(formatted_line))

                if len(diff_lines) > MAX_DIFF_LINES:
                    content.append(
                        f"\n... and {len(diff_lines) - MAX_DIFF_LINES} more lines"
                    )

            content_widget.update(content)
            self._diff_text = content

        except Exception as e:
            self._show_error_in_tab("diff", f"Error loading diff: {str(e)}")

    def jump_hunk(self, direction: int) -> None:
        """Jump by one hunk in the displayed diff, wrapping at either end."""
        if self.select_mode:
            self.app.notify("Exit select mode to navigate changes")
            return
        if self.query_one("#main-tabs", TabbedContent).active != "diff":
            self.app.notify("Open Diff (d) to navigate changes")
            return

        display = self.query_one("#diff-display", Static)
        container = self.query_one("#diff-container", ScrollableContainer)
        width = max(1, display.content_size.width)

        def height(block: str) -> int:
            if not self.word_wrap:
                return block.count("\n") + 1
            return Content(block).get_height(display.styles, width)

        text = self._diff_text
        positions = hunk_positions(text.plain, height) if text else []
        if not text or not positions:
            self.app.notify("No changes in this preview")
            return

        rows = [row + display.styles.padding.top for row, _, _ in positions]
        index = next_hunk(rows, direction, round(container.scroll_y), self._last_hunk)
        _, start, end = positions[index]
        highlighted = text.copy()
        highlighted.stylize("reverse bold", start, end)
        display.update(highlighted, layout=False)
        container.scroll_to(x=0, y=rows[index], animate=False, immediate=True)
        self._last_hunk = (index, round(container.scroll_y))

    def _show_backup(self, file_info: Dict, machine_id: str):
        """バックアップファイル内容表示"""
        try:
            # ローカル専用ファイルの場合は特別な処理
            if file_info.get("local_only", False):
                self._show_local_only_backup(file_info)
                return
            # 暗号化ファイルの場合は特別な処理
            if file_info.get("encrypted", False):
                self._show_encrypted_backup(file_info, machine_id)
                return

            # データベースファイルの内容を取得
            preview_lines = self.file_adapter.get_file_content_preview(
                machine_id, file_info, max_lines=MAX_PREVIEW_LINES
            )

            # 共通のコンテンツ処理メソッドを使用
            processed_content = self._process_file_content_for_display(
                preview_lines, file_info, "database"
            )

            content_widget = self.query_one("#backup-display", Static)
            content_widget.update(processed_content)

        except Exception as e:
            self._show_error_in_tab("backup", f"Error loading backup: {str(e)}")

    def _show_encrypted_backup(self, file_info: Dict, machine_id: str):
        """暗号化ファイルのバックアップ内容表示"""
        # 暗号化ファイルの内容を取得
        preview_lines = self.file_adapter.get_file_content_preview(
            machine_id, file_info, max_lines=MAX_PREVIEW_LINES
        )

        # 共通のコンテンツ処理メソッドを使用
        processed_content = self._process_file_content_for_display(
            preview_lines, file_info, "encrypted database"
        )

        content_widget = self.query_one("#backup-display", Static)
        content_widget.update(processed_content)

    def _show_local_only_backup(self, file_info: Dict):
        """ローカル専用ファイルのバックアップタブ表示"""
        try:
            # ローカルファイルの内容を取得
            preview_lines = self.file_adapter.get_local_file_content_preview(
                file_info, max_lines=MAX_PREVIEW_LINES
            )

            # 共通のコンテンツ処理メソッドを使用
            processed_content = self._process_file_content_for_display(
                preview_lines, file_info, "local"
            )

            content_widget = self.query_one("#backup-display", Static)
            content_widget.update(processed_content)

        except Exception as e:
            self._show_error_in_tab("backup", f"Error loading local file: {str(e)}")

    def _show_info(self, file_info: Dict):
        """ファイル情報表示"""
        try:
            # ファイルサイズを人間可読形式に変換
            def format_size(size_bytes):
                if size_bytes == 0:
                    return "0 B"
                elif size_bytes < 1024:
                    return f"{size_bytes} B"
                elif size_bytes < 1024**2:
                    return f"{size_bytes / 1024:.1f} KB"
                elif size_bytes < 1024**3:
                    return f"{size_bytes / (1024**2):.1f} MB"
                else:
                    return f"{size_bytes / (1024**3):.1f} GB"

            # タイムスタンプを人間可読形式に変換
            def format_timestamp(timestamp):
                if timestamp is None:
                    return "N/A"
                import datetime

                dt = datetime.datetime.fromtimestamp(timestamp)
                return dt.strftime("%Y-%m-%d %H:%M:%S")

            # 同期ステータスを判定（既存のdiff機能を活用）
            def get_sync_status_and_direction():
                if file_info.get("local_only", False):
                    return "LOCAL-ONLY", "cyan", "+"
                elif not file_info.get("local_exists", False):
                    return "MISSING", "red", "↓"

                # 既存のget_file_diffを使用してファイル内容を比較
                try:
                    diff_data = self.file_adapter.get_file_diff(
                        self.current_machine, file_info
                    )
                    has_changes = diff_data.get("has_changes", False)

                    if not has_changes:
                        return "UP-TO-DATE", "green", "✓"
                    else:
                        # タイムスタンプで方向を判定
                        local_mtime = file_info.get("local_mtime", 0)
                        backup_mtime = file_info.get("backup_mtime", 0)
                        time_diff = local_mtime - backup_mtime

                        if time_diff > 2:  # ローカルが新しい
                            return "AHEAD", "yellow", "↑"
                        elif time_diff < -2:  # バックアップが新しい
                            return "BEHIND", "yellow", "↓"
                        else:
                            return "MODIFIED", "yellow", "M"

                except Exception:
                    # エラー時はタイムスタンプベースで判定
                    local_mtime = file_info.get("local_mtime", 0)
                    backup_mtime = file_info.get("backup_mtime", 0)
                    time_diff = local_mtime - backup_mtime

                    if abs(time_diff) < 2:
                        return "UP-TO-DATE", "green", "✓"
                    elif time_diff > 0:
                        return "AHEAD", "yellow", "↑"
                    else:
                        return "BEHIND", "yellow", "↓"

            # Git風の時刻比較アイコンを取得
            def get_time_comparison_icon():
                if file_info.get("local_only", False):
                    return "+"  # ローカル専用
                elif not file_info.get("local_exists", False):
                    return "✗"

                # 統一されたファイル状態分析を使用
                from pathlib import Path

                local_path = Path(file_info.get("local_path", ""))
                backup_path = Path(file_info.get("backup_path", ""))
                local_mtime = file_info.get("local_mtime", 0)
                backup_mtime = file_info.get("backup_mtime", 0)

                status = self.file_adapter.file_manager.analyze_file_status(
                    local_path, backup_path, local_mtime, backup_mtime
                )

                if not status["changed"]:
                    return "="  # equal
                elif status["change_type"] == "ahead":
                    return "↑"  # ahead
                elif status["change_type"] == "behind":
                    return "↓"  # behind
                else:
                    return "M"  # changed but unknown direction

            # 差分統計を取得（既存のdiff機能を活用）
            def get_diff_stats():
                if not file_info.get("local_exists", False):
                    return "Local file missing - needs restore"

                try:
                    # 既存のget_file_diffを使用
                    diff_data = self.file_adapter.get_file_diff(
                        self.current_machine, file_info
                    )
                    has_changes = diff_data.get("has_changes", False)

                    if not has_changes:
                        return "Content identical"
                    else:
                        # サイズ差も表示
                        local_size = file_info.get("local_size", 0)
                        backup_size = file_info.get("size", 0)
                        size_diff = local_size - backup_size

                        if size_diff == 0:
                            return "Content differs (same size)"
                        elif size_diff > 0:
                            return (
                                f"Content differs (+{format_size(size_diff)} locally)"
                            )
                        else:
                            return (
                                f"Content differs (-{format_size(-size_diff)} locally)"
                            )

                except Exception:
                    # エラー時はサイズベース比較
                    local_size = file_info.get("local_size", 0)
                    backup_size = file_info.get("size", 0)
                    size_diff = local_size - backup_size

                    if size_diff == 0:
                        return "Same size (comparison failed)"
                    elif size_diff > 0:
                        return f"+{format_size(size_diff)} larger locally"
                    else:
                        return f"-{format_size(-size_diff)} smaller locally"

            # 基本情報
            name = file_info.get("name", "Unknown")
            backup_size = file_info.get("size", 0)
            local_size = file_info.get("local_size", 0)
            encrypted = file_info.get("encrypted", False)
            local_exists = file_info.get("local_exists", False)

            # タイムスタンプ
            backup_mtime = file_info.get("backup_mtime")
            local_mtime = file_info.get("local_mtime")

            # ステータスと方向
            sync_status, sync_color, status_icon = get_sync_status_and_direction()
            time_icon = get_time_comparison_icon()
            diff_stats = get_diff_stats()

            # Rich Textでスタイル付きコンテンツを作成
            from rich.text import Text

            content = Text()

            # ファイル名（大きなヘッダー）
            content.append(f"{name}\n", style="bold")
            content.append("\n")

            # 同期ステータス（最重要情報を先頭に）
            content.append("Status: ", style="bold cyan")
            content.append(sync_status, style=f"bold {sync_color}")
            content.append(f" {status_icon}", style=sync_color)
            content.append("\n\n")

            # サイズ情報
            content.append("Size: ", style="bold cyan")
            content.append(f"Backup {format_size(backup_size)}")
            if local_exists:
                content.append(f" | Local {format_size(local_size)}")
            content.append("\n")

            # 暗号化状態
            content.append("Encrypted: ", style="bold cyan")
            if encrypted:
                content.append("Yes (AES-256-GCM)", style="green")
            else:
                content.append("No", style="dim")
            content.append("\n")

            # 最終更新日時
            content.append("\n")
            content.append("Last Modified", style="bold cyan")
            content.append(f" {time_icon}:\n")
            content.append("  Backup: ", style="dim")
            content.append(f"{format_timestamp(backup_mtime)}\n")
            if local_exists:
                content.append("  Local:  ", style="dim")
                content.append(f"{format_timestamp(local_mtime)}\n")
            else:
                content.append("  Local:  ", style="dim")
                content.append("File not found\n", style="red")

            # 差分統計（差分がある場合のみ表示）
            if diff_stats and diff_stats != "No differences":
                content.append("\n")
                content.append("Differences: ", style="bold cyan")
                content.append(diff_stats)
                content.append("\n")

            # パス情報
            content.append("\n")
            content.append("Paths:\n", style="bold cyan")
            content.append("  Local:  ", style="dim")
            content.append(f"{file_info.get('local_path', 'N/A')}\n")
            content.append("  Backup: ", style="dim")
            content.append(f"{file_info.get('backup_path', 'N/A')}")

            content_widget = self.query_one("#info-display", Static)
            content_widget.update(content)

        except Exception as e:
            self._show_error_in_tab("info", f"Error loading file info: {str(e)}")

    def _show_split_view(self, file_info: Dict, machine_id: str):
        """スプリットビュー表示（Local + Databaseコンテンツを並べて表示）"""
        try:
            # Local content
            try:
                local_lines = self.file_adapter.get_local_file_content_preview(
                    file_info, max_lines=MAX_PREVIEW_LINES
                )
                local_syntax = self._process_file_content_for_display(
                    local_lines, file_info, "local"
                )
            except Exception as e:
                local_syntax = Text(f"Error reading local file: {str(e)}", style="red")

            # Backup content
            try:
                # 暗号化ファイルも含めて通常通り取得（file_adapterが自動的に復号化処理を行う）
                backup_lines = self.file_adapter.get_file_content_preview(
                    machine_id, file_info, max_lines=MAX_PREVIEW_LINES
                )
                backup_syntax = self._process_file_content_for_display(
                    backup_lines, file_info, "database"
                )
            except Exception as e:
                backup_syntax = Text(
                    f"Error reading backup file: {str(e)}", style="red"
                )

            # Update both split displays
            local_widget = self.query_one("#split-local-display", Static)
            backup_widget = self.query_one("#split-backup-display", Static)

            local_widget.update(local_syntax)
            backup_widget.update(backup_syntax)

        except Exception as e:
            # Fallback error display
            try:
                local_widget = self.query_one("#split-local-display", Static)
                backup_widget = self.query_one("#split-backup-display", Static)
                error_text = Text(f"Error in split view: {str(e)}", style="red")
                local_widget.update(error_text)
                backup_widget.update(error_text)
            except Exception:
                # ウィジェットが見つからない場合は無視
                pass

    def _process_file_content_for_display(
        self, content_lines: list, file_info: Dict, content_type: str
    ):
        """
        ファイルコンテンツを表示用に処理（バイナリ判定、シンタックスハイライト含む）

        Args:
            content_lines: ファイルの内容（行のリスト）
            file_info: ファイル情報
            content_type: 'local' または 'database'

        Returns:
            Textualで表示可能なRichオブジェクト
        """
        try:
            # コンテンツが空またはエラーの場合
            if not content_lines or not isinstance(content_lines, list):
                return Text(
                    f"{content_type.title()} file not found or empty", style="dim"
                )

            # リストを文字列に結合
            content_str = "\n".join(content_lines)

            # エラーメッセージのチェック
            if content_str.startswith("Local file does not exist"):
                info_text = Text()
                info_text.append("Local file does not exist\n\n", style="yellow")
                info_text.append(
                    "Use 'Restore' (R) to restore from backup", style="dim"
                )
                return info_text
            elif content_str.startswith("File not found in backup"):
                return Text(
                    f"{content_type.title()} file not found in backup",
                    style="yellow",
                )

            # 内容が空の場合
            if not content_str.strip():
                return Text(f"{content_type.title()} file is empty", style="dim")

            # バイナリファイル判定
            content_bytes = content_str.encode("utf-8", errors="ignore")
            if _is_binary_content(content_bytes):
                # バイナリファイルの情報表示
                filename = file_info.get("name", "unknown")
                file_size = len(content_bytes)

                binary_info = Text()
                binary_info.append("Binary File\n\n", style="bold")
                binary_info.append("File: ", style="bold cyan")
                binary_info.append(f"{filename}\n")
                binary_info.append("Size: ", style="bold cyan")
                binary_info.append(f"{file_size} bytes\n")
                binary_info.append("Type: ", style="bold cyan")
                binary_info.append(f"{content_type.title()}\n\n")

                # 小さなファイルはヘックス表示
                if file_size <= HEX_PREVIEW_MAX_SIZE:
                    binary_info.append("Hex Preview:\n", style="dim")
                    hex_preview = content_bytes[:HEX_PREVIEW_BYTES].hex()
                    # 16バイトごとに改行
                    for i in range(0, len(hex_preview), HEX_LINE_WIDTH):
                        binary_info.append(
                            hex_preview[i : i + HEX_LINE_WIDTH] + "\n", style="dim"
                        )
                else:
                    binary_info.append(
                        "Use external tools to view binary content", style="dim"
                    )

                return binary_info

            # テキストファイルのシンタックスハイライト
            filename = file_info.get("name", "")
            try:
                lexer = Syntax.guess_lexer(filename, content_str)
                return Syntax(
                    content_str,
                    lexer,
                    theme="monokai",
                    line_numbers=True,
                    word_wrap=self.word_wrap,
                )
            except Exception:
                # シンタックスハイライトに失敗した場合はプレーンテキスト
                return Text(content_str, no_wrap=not self.word_wrap)

        except Exception as e:
            return Text(
                f"Error processing {content_type} content: {str(e)}", style="red"
            )

    def _show_error_in_tab(self, tab_id: str, error_message: str) -> None:
        """指定されたタブにエラーメッセージを表示"""
        try:
            content_widget = self.query_one(f"#{tab_id}-display", Static)
            error_text = Text(f"Error: {error_message}", style="red")
            content_widget.update(error_text)
        except Exception:
            # ウィジェットが見つからない場合は無視
            pass

    def _show_local_content(self, file_info: Dict):
        """ローカルファイルの内容表示"""
        try:
            # ローカルファイルの内容を取得
            local_lines = self.file_adapter.get_local_file_content_preview(
                file_info,
                max_lines=MAX_PREVIEW_LINES,
            )

            # 共通のコンテンツ処理メソッドを使用
            processed_content = self._process_file_content_for_display(
                local_lines, file_info, "local"
            )

            content_widget = self.query_one("#local-display", Static)
            content_widget.update(processed_content)

        except Exception as e:
            self._show_error_in_tab(
                "local", f"Error loading local file content: {str(e)}"
            )

    def _format_diff_line(self, line: str) -> Text:
        """差分行をフォーマット（Richマークアップの安全な使用）

        Args:
            line: フォーマットする差分行

        Returns:
            スタイル付きのRich Textオブジェクト
        """
        text = Text()

        if line.startswith("+"):
            text.append(line, style="green")
        elif line.startswith("-"):
            text.append(line, style="red")
        elif line.startswith("@@"):
            text.append(line, style="cyan")
        else:
            text.append(line)

        return text

    def get_copyable_text(self) -> tuple[str | None, str]:
        """現在アクティブなタブのプレーンテキストを取得

        Returns:
            (テキスト or None, タブ名) のタプル。
            Splitタブやコンテンツがない場合はNoneを返す。
        """
        try:
            tabs = self.query_one("#main-tabs", TabbedContent)
            active_tab = tabs.active
        except Exception:
            return None, ""

        if active_tab == "split":
            return None, "Split"

        display_id_map = {
            "backup": ("backup-display", "Backup"),
            "local": ("local-display", "Local"),
            "diff": ("diff-display", "Diff"),
            "info": ("info-display", "Info"),
        }

        if active_tab not in display_id_map:
            return None, ""

        widget_id, tab_name = display_id_map[active_tab]
        try:
            widget = self.query_one(f"#{widget_id}", Static)
            renderable = widget.renderable

            # Rich renderable からプレーンテキストを抽出
            if isinstance(renderable, str):
                return renderable, tab_name
            elif isinstance(renderable, Text):
                return renderable.plain, tab_name
            elif isinstance(renderable, Syntax):
                return renderable.code, tab_name
            else:
                # その他のRich renderableはstr変換を試みる
                return str(renderable), tab_name
        except Exception:
            return None, ""

    def get_select_mode_text(self) -> tuple[Optional[str], str, bool]:
        """Get copy-target text while in select mode.

        Returns:
            (text, tab_name, was_selection)
            - text: the string to copy, or None when unavailable
            - tab_name: human-readable tab label (Backup/Local/Diff)
            - was_selection: True if the user had an active range selection
        """
        if not self.select_mode:
            return None, "", False

        try:
            tabs = self.query_one("#main-tabs", TabbedContent)
            active_tab = tabs.active
        except Exception:
            return None, "", False

        if active_tab not in self.SELECT_MODE_TABS:
            return None, "", False

        try:
            textarea = self.query_one(f"#{active_tab}-textarea", TextArea)
        except Exception:
            return None, "", False

        tab_label = {"backup": "Backup", "local": "Local", "diff": "Diff"}.get(
            active_tab, ""
        )

        selected = textarea.selected_text
        if selected:
            return selected, tab_label, True
        return textarea.text, tab_label, False

    def enter_select_mode(self) -> None:
        """Enter selectable preview mode for the active tab.

        Loads the current preview content into a read-only TextArea so the
        user can mouse-select and copy text. Encrypted files are handled the
        same as plain files: the decrypted string already lives in memory, so
        no new temp file is created on disk.
        """
        try:
            tabs = self.query_one("#main-tabs", TabbedContent)
            active_tab = tabs.active
        except Exception:
            return

        if active_tab == "split":
            self.app.notify(
                "Select mode is not available in Split view.",
                severity="warning",
            )
            return

        if active_tab not in self.SELECT_MODE_TABS:
            # Info tab: no need for text selection.
            return

        text, _ = self.get_copyable_text()
        if text is None or not text:
            self.app.notify("No content to select.", severity="warning")
            return

        try:
            textarea = self.query_one(f"#{active_tab}-textarea", TextArea)
        except Exception:
            return

        textarea.text = text
        textarea.language = self._guess_textarea_language(active_tab)
        # Reset cursor to top so the user starts from a predictable position.
        textarea.move_cursor((0, 0))
        self.select_mode = True

    def exit_select_mode(self) -> None:
        """Leave select mode, restoring the rich preview."""
        if self.select_mode:
            self.select_mode = False

    def watch_select_mode(self, mode: bool) -> None:
        """Swap rich preview <-> TextArea visibility for selectable tabs."""
        for tab_id in self.SELECT_MODE_TABS:
            try:
                container = self.query_one(f"#{tab_id}-container", ScrollableContainer)
                textarea = self.query_one(f"#{tab_id}-textarea", TextArea)
            except Exception:
                continue

            if mode:
                container.add_class("hidden")
                textarea.remove_class("hidden")
            else:
                textarea.add_class("hidden")
                container.remove_class("hidden")
                # Drop decrypted content from the TextArea once mode exits,
                # so it isn't sitting in widget state any longer than needed.
                textarea.text = ""

        if mode:
            self.border_title = "── SELECT ── (ESC to exit)"
            try:
                tabs = self.query_one("#main-tabs", TabbedContent)
                textarea = self.query_one(f"#{tabs.active}-textarea", TextArea)
                textarea.focus()
            except Exception:
                pass
        else:
            self.border_title = None

    def _guess_textarea_language(self, tab_id: str) -> Optional[str]:
        """Map the current file's extension to a TextArea syntax language.

        Returns None for unknown types so TextArea falls back to plain text.
        """
        # Diff tab content has its own structure; let tree-sitter handle if
        # available, otherwise plain text is fine for selection.
        if tab_id == "diff":
            return None

        if not self.current_file:
            return None

        filename = self.current_file.get("name", "")
        if not filename:
            return None

        lower = filename.lower()
        ext_map = {
            ".py": "python",
            ".js": "javascript",
            ".jsx": "javascript",
            ".ts": "javascript",
            ".tsx": "javascript",
            ".sh": "bash",
            ".bash": "bash",
            ".zsh": "bash",
            ".json": "json",
            ".yaml": "yaml",
            ".yml": "yaml",
            ".toml": "toml",
            ".md": "markdown",
            ".html": "html",
            ".htm": "html",
            ".css": "css",
            ".sql": "sql",
            ".go": "go",
            ".rs": "rust",
            ".xml": "xml",
            ".java": "java",
            ".kt": "kotlin",
        }
        for ext, lang in ext_map.items():
            if lower.endswith(ext):
                return lang

        # Shell-flavored dotfiles without an extension (.zshrc, .bashrc, etc).
        if "zsh" in lower or "bash" in lower or "profile" in lower:
            return "bash"

        return None
