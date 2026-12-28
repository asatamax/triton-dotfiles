#!/usr/bin/env python3
"""
Dotfiles管理 - ファイル操作モジュール
"""

import os
import shutil
import difflib
import hashlib
import fnmatch
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Generator, Any
from datetime import datetime
from dataclasses import dataclass, field
from colorama import Fore, Style, init

# ホーム外のファイルをアーカイブする際の予約ディレクトリ名（絶対パスを再現する）
ARCHIVE_OUTSIDE_HOME_DIR = "_root"

# システム保護パス設定
# 注意: 実際の保護は is_system_protected_path() メソッドで TRITON_DIR を使用して動的に行われます
# 以下のパスは ${TRITON_DIR} 内で保護される相対パス:
# - master.key              # 暗号化キー（セキュリティクリティカル）
# - archives/               # アーカイブフォルダ（無限再帰防止）
# - archives/**             # アーカイブフォルダ内容
# - .version_cache.json     # バージョンチェックキャッシュ（一時ファイル）
#
# 注意: config.yml は意図的に保護対象外（ユーザーがバックアップしたい場合があるため）

# 暗号化モジュール、Gitマネージャー、ファイル比較マネージャーのインポート
from .preview_state import PreviewState
from .restore_preview import restore_pair
from ..utils import (
    ARCHIVE_TIMESTAMP_FORMAT,
    GLOB_CHARS_PATTERN,
    backup_relative_destination,
    create_unique_archive_dir,
    import_class_from_module,
    get_triton_dir,
    direct_path_violation,
    destination_violation,
    is_direct_path,
    is_within_directory,
    machine_name_violation,
    make_dirs,
    make_private_dirs,
    matches_any_pattern,
    normalize_direct_path,
    matches_glob_pattern,
    separate_direct_and_pattern_files,
    target_backup_subdir,
    write_private_file,
)
from .file_comparison_manager import FileComparisonManager, ComparisonMethod

get_encryption_manager = import_class_from_module(
    "encryption", "get_encryption_manager"
)
GitManager = import_class_from_module("managers.git_manager", "GitManager")

# coloramaの初期化
init(autoreset=True)


@dataclass
class FileInfo:
    """ファイル情報"""

    path: Path
    relative_path: str
    exists: bool
    size: Optional[int] = None
    mtime: Optional[float] = None

    def __post_init__(self):
        if self.exists:
            stat = self.path.stat()
            self.size = stat.st_size
            self.mtime = stat.st_mtime


@dataclass
class PatternMatchResult:
    """パターンマッチング結果（dry-run出力用）"""

    total_scanned: int = 0
    blacklist_blocked: List[Tuple[str, str]] = field(
        default_factory=list
    )  # (file_path, matched_pattern)
    pattern_matched: List[Tuple[str, str]] = field(
        default_factory=list
    )  # (file_path, matched_pattern)
    pattern_excluded: List[Tuple[str, str]] = field(
        default_factory=list
    )  # (file_path, matched_pattern)
    would_backup: int = 0


# ファイル収集判定の結果種別（backup/cleanup共通）
DECISION_INCLUDED = "included"
DECISION_BLACKLISTED = "blacklisted"
DECISION_EXCLUDED = "excluded"
# cleanup専用: 設定パターンでは判断できないため削除理由にしない
# （暗号化無効時のencrypt_list、通常ファイルでないdirect path）
DECISION_SKIPPED = "skipped"


@dataclass
class TargetScope:
    """cleanup時の除外判定用に1回だけ事前計算するtarget情報"""

    target: Any
    expanded_path: Path
    backup_prefix: tuple[str, ...]  # マシンディレクトリからのバックアップ先（パス要素）
    # Phase 1の相対パス（Path化のみ、".."は保持） → collect_target_files()と同じ正規化の表記
    direct_paths: dict[Path, str]
    # direct pathの正規化後のバックアップ先（マシンディレクトリからの相対） → Phase 1の表記
    direct_destinations: dict[Path, list[str]]
    # collect_target_files()と同じく、拒否されるものも含めてdirect pathのみで構成される
    direct_only: bool
    unresolved: bool  # 未定義の環境変数を含む


def separate_patterns(patterns: List[str]) -> Tuple[List[str], List[str]]:
    """
    パターンリストをinclusionとexclusionに分離

    Args:
        patterns: パターンリスト（!プレフィックスで除外）

    Returns:
        (inclusion_patterns, exclusion_patterns)のタプル
    """
    include_patterns = []
    exclude_patterns = []

    for pattern in patterns:
        if pattern.startswith("!"):
            # !を除去してexclusionリストに追加
            exclude_patterns.append(pattern[1:])
        else:
            include_patterns.append(pattern)

    return include_patterns, exclude_patterns


def evaluate_patterns_sequential(
    path: Path, patterns: List[str]
) -> Tuple[bool, Optional[str]]:
    """
    パターンを順番に評価し、最後にマッチしたパターンの種類で判定（re-inclusion対応）

    gitignore風の挙動: パターンは順番に評価され、最後にマッチしたパターンが勝つ

    Example:
        patterns = ["**/*.xml", "!**/confs/*.xml", "**/confs/my-settings.xml"]
        - **/*.xml にマッチ → included = True
        - !**/confs/*.xml にマッチ → included = False
        - **/confs/my-settings.xml にマッチ → included = True (re-inclusion)

    direct path（"/"を含むglobでない項目、"!"付きを含む）はその位置での、
    正規化した相対パスとの完全一致として評価する（backup の両フェーズと cleanup で共通）。

    Args:
        path: チェック対象のパス（相対パス）
        patterns: パターンリスト（!プレフィックスで除外）

    Returns:
        (included, matched_pattern): 含めるべきかと、最後にマッチしたパターン
    """
    included = False
    matched_pattern = None
    normalized_path = os.path.normpath(str(path))

    for pattern in patterns:
        negated = pattern.startswith("!")
        body = pattern[1:] if negated else pattern
        if is_direct_path(body):
            # direct path（"!"付きを含む）は正規化した相対パスとの完全一致
            matched = normalize_direct_path(body) == normalized_path
        else:
            matched = matches_glob_pattern(path, body)

        if matched:
            included = not negated
            matched_pattern = pattern

    return included, matched_pattern


@dataclass
class FileDiff:
    """ファイル差分情報"""

    path: str
    status: str  # 'added', 'modified', 'deleted', 'unchanged'
    source_file: Optional[FileInfo] = None
    target_file: Optional[FileInfo] = None
    diff_lines: Optional[List[str]] = None


class FileManager:
    """ファイル操作を管理するクラス"""

    def __init__(self, config_manager):
        self.config_manager = config_manager

        # Tritonディレクトリを統一的に取得
        self.triton_dir = get_triton_dir()

        # リポジトリルートを決定
        if config_manager.config.repository.path:
            # config.ymlでrepository.pathが指定されている場合
            self.repo_root = Path(
                config_manager.expand_path(config_manager.config.repository.path)
            )
        else:
            # 未指定の場合はconfig.ymlと同じディレクトリ
            self.repo_root = Path(config_manager.config_path).parent
        self.encryption_manager = None
        self.git_manager = GitManager(self.repo_root)

        # 暗号化が有効な場合、EncryptionManagerを初期化
        if config_manager.config.encryption.enabled:
            key_file = None
            if config_manager.config.encryption.key_file:
                key_file = config_manager.expand_path(
                    config_manager.config.encryption.key_file
                )
            self.encryption_manager = get_encryption_manager(key_file)

        # 設定されたキーファイルはTRITON_DIR外にあってもバックアップ対象にしない
        self.protected_key_file = None
        if config_manager.config.encryption.key_file:
            self.protected_key_file = (
                config_manager.expand_path(config_manager.config.encryption.key_file)
                .expanduser()
                .resolve()
            )

        # 統一ファイル比較マネージャーを初期化
        self.file_comparison_manager = FileComparisonManager(self.encryption_manager)

    def is_system_protected_path(self, file_path: Path) -> bool:
        """システム保護パスかどうかをチェック（TRITON_DIR対応）"""
        # ファイルパスを絶対パスに正規化
        file_abs = Path(file_path).expanduser().resolve()

        # 設定されたキーファイル（暗号化キー、場所を問わない）
        if self.protected_key_file is not None and file_abs == self.protected_key_file:
            return True

        # Tritonディレクトリ内かチェック
        try:
            if file_abs.is_relative_to(self.triton_dir):
                # Tritonディレクトリからの相対パスを取得
                relative_to_triton = file_abs.relative_to(self.triton_dir)
                relative_str = str(relative_to_triton)

                # master.keyファイルの保護（暗号化キー）
                if relative_str == "master.key":
                    return True

                # archives/フォルダとその中身の保護（無限再帰防止）
                if relative_str == "archives" or relative_str.startswith("archives/"):
                    return True

                # .version_cache.jsonの保護（一時キャッシュファイル）
                if relative_str == ".version_cache.json":
                    return True

                # config.ymlは保護しない（バックアップ可能）
                # ユーザーが設定をバックアップしたい場合があるため

            return False

        except ValueError:
            # is_relative_to や relative_to でエラーが発生した場合
            return False

    def is_cosmetic_system_file(self, filename: str, patterns: list[str]) -> bool:
        """
        見た目上の理由で非表示にすべきシステムファイルかどうかをチェック。

        .DS_Store, Thumbs.db などの OS 生成ファイルを対象とする。
        セキュリティ保護（master.key等）とは異なり、ユーザー設定でオフにできる。

        Args:
            filename: チェックするファイル名
            patterns: システムファイルパターンのリスト（fnmatch形式）

        Returns:
            パターンにマッチすればTrue
        """
        import fnmatch

        for pattern in patterns:
            if fnmatch.fnmatch(filename, pattern):
                return True
        return False

    def should_exclude_from_ui(
        self,
        file_path: Path,
        hide_system_files: bool = True,
        system_file_patterns: list[str] | None = None,
    ) -> bool:
        """
        UI表示から除外すべきファイルかどうかを判定（CLI/TUI共通）。

        2種類のフィルタリングを統合:
        1. セキュリティ保護（master.key, archives/）: 常に除外、設定で変更不可
        2. 見た目系システムファイル（.DS_Store等）: hide_system_filesで切り替え可能

        Args:
            file_path: チェックするファイルパス
            hide_system_files: システムファイルを非表示にするかどうか
            system_file_patterns: システムファイルパターンのリスト

        Returns:
            除外すべきならTrue
        """
        # 1. セキュリティ保護パス（常にチェック - 設定で無効化不可）
        if self.is_system_protected_path(file_path):
            return True

        # 2. 見た目上のシステムファイル（設定による）
        if hide_system_files and system_file_patterns:
            file_path_obj = Path(file_path)
            filename = file_path_obj.name
            if self.is_cosmetic_system_file(filename, system_file_patterns):
                return True
            # 相対パス全体でもチェック（パス内にパターンマッチするものがあるか）
            for part in file_path_obj.parts:
                if self.is_cosmetic_system_file(part, system_file_patterns):
                    return True

        return False

    def get_backup_dir(self, machine_name: str) -> Path:
        """バックアップディレクトリのパスを取得

        マシン名はリポジトリ直下の1要素でなければならない（全ての書き込み・削除の
        基準ディレクトリになるため）。不正な名前は補正せずエラーにする。

        Raises:
            ValueError: マシン名がリポジトリ直下の1要素として安全でない場合
        """
        violation = machine_name_violation(machine_name)
        backup_dir = self.repo_root / machine_name if not violation else None
        if backup_dir is None or not is_within_directory(backup_dir, self.repo_root):
            raise ValueError(
                f"Invalid machine name '{machine_name}': "
                f"{violation or 'must stay inside the repository'}. "
                "Set repository.machine_name in config.yml to a single folder name."
            )
        if backup_dir.is_symlink():
            # リポジトリ内のシンボリックリンク（gitで持ち込める）で書き込み先が外へ向かうのを防ぐ
            raise ValueError(
                f"Machine directory {backup_dir} is a symlink; refusing to use it. "
                "Replace it with a real directory inside the repository."
            )
        return backup_dir

    def ensure_machine_backup_dir(self, machine_name: str) -> Optional[Path]:
        """自マシンのバックアップディレクトリを確保する。

        リポジトリが存在する場合のみ、マシンフォルダを作成する
        （リポジトリ自体の作成はinit/joinの責務であり、ここでは行わない）。
        参加直後のマシンがTUIのマシン一覧に必ず現れるようにするための処理。

        Args:
            machine_name: マシン名。

        Returns:
            作成（または既存確認）したディレクトリのPath。
            リポジトリが存在しない場合はNone。
        """
        if not self.repo_root.exists():
            return None

        backup_dir = self.get_backup_dir(machine_name)
        backup_dir.mkdir(exist_ok=True)
        return backup_dir

    def is_machine_directory(self, directory: Path) -> bool:
        """ディレクトリがマシンディレクトリかどうかを判定"""
        # ドットで始まる = システムディレクトリ
        if directory.name.startswith("."):
            return False

        # ディレクトリでない場合は除外
        if not directory.is_dir():
            return False

        # 設定ファイルの除外リストをチェック
        excluded_dirs = self.config_manager.get_excluded_directories()
        if directory.name in excluded_dirs:
            return False

        # ファイルが存在する = マシンディレクトリ（空のディレクトリは除外）
        return any(f.is_file() for f in directory.rglob("*"))

    def get_available_machines(self) -> List[Dict[str, Any]]:
        """利用可能なマシン一覧を取得"""
        machines = []

        if not self.repo_root.exists():
            return machines

        for item in self.repo_root.iterdir():
            if self.is_machine_directory(item):
                # ファイル数をカウント
                file_count = sum(1 for f in item.rglob("*") if f.is_file())
                machines.append({"name": item.name, "file_count": file_count})

        return machines

    def create_restore_archive(self, timestamp: str = None) -> Path:
        """復元時の既存ファイルアーカイブディレクトリを作成（TRITON_DIR対応）"""
        if not timestamp:
            timestamp = datetime.now().strftime(ARCHIVE_TIMESTAMP_FORMAT)

        # 同一秒の実行でも別ディレクトリにする（既存アーカイブを上書きしない）
        return create_unique_archive_dir(self.triton_dir / "archives", timestamp)

    def _ensure_restore_archive_root(
        self, restore_archive_root: Optional[Path]
    ) -> Path:
        """必要に応じてアーカイブルートを作成"""
        if restore_archive_root is None:
            restore_archive_root = self.create_restore_archive()
        return restore_archive_root

    def _archive_restore_destination(
        self,
        destination_file: Path,
        restore_archive_root: Optional[Path],
        results: Dict[str, List[str]],
    ) -> Optional[Path]:
        """復元で上書きされる実ファイルを必要に応じてアーカイブする"""
        if not destination_file.exists():
            return restore_archive_root

        restore_archive_root = self._ensure_restore_archive_root(restore_archive_root)
        archived_file = self.archive_existing_file(
            destination_file, restore_archive_root
        )
        if archived_file:
            print(f"Archived existing: {destination_file.name}")
            results["backed_up"].append(str(archived_file))

        return restore_archive_root

    def _prepare_output_parent(
        self,
        output_file: Path,
        private: bool,
        created_dirs: set[Path] | None = None,
    ) -> None:
        """出力先の親ディレクトリを作成（復号化した平文用は0o700）

        Args:
            output_file: 出力ファイル
            private: 復号化した平文の出力かどうか
            created_dirs: 同じ復元実行で作成したディレクトリの記録（省略可）。
                平文の出力時は、この実行で作成した祖先も0o700にする
                （先に通常ファイルの復元で作られた共有ディレクトリ対策）。
                既存のディレクトリの権限は変更しない。
        """
        if private:
            created = make_private_dirs(output_file.parent)
        else:
            created = make_dirs(output_file.parent)

        if created_dirs is None:
            return
        created_dirs.update(created)
        if private:
            for directory in (output_file.parent, *output_file.parent.parents):
                if directory in created_dirs:
                    directory.chmod(0o700)

    def _is_file_unchanged_for_restore(
        self, backup_file: Path, actual_dest_file: Path, relative_path: Path
    ) -> bool:
        """復元時のファイル比較：bit-perfect比較でファイルが同一かチェック

        Args:
            backup_file: バックアップファイルのパス
            actual_dest_file: 実際の復元先ファイルのパス
            relative_path: 表示用の相対パス

        Returns:
            bool: ファイルが同一の場合True、異なる場合False
        """
        try:
            if backup_file.suffix == ".enc":
                # 暗号化ファイルの場合は復号化して比較
                if self.encryption_manager and actual_dest_file.exists():
                    try:
                        with open(backup_file, "rb") as src:
                            encrypted_data = src.read()
                        decrypted_data = self.encryption_manager.decrypt_data(
                            encrypted_data
                        )

                        with open(actual_dest_file, "rb") as local_file:
                            local_data = local_file.read()

                        if decrypted_data == local_data:
                            print(f"Unchanged (skipped): {relative_path}")
                            return True
                    except Exception:
                        # 復号化や比較に失敗した場合は復元処理を続行
                        return False
            else:
                # 通常ファイルのハッシュ比較
                comparison_result = self.file_comparison_manager.are_files_identical(
                    backup_file, actual_dest_file, ComparisonMethod.HASH
                )
                if comparison_result.identical:
                    print(f"Unchanged (skipped): {relative_path}")
                    return True

            return False
        except Exception:
            return False

    def archive_existing_file(
        self, file_path: Path, archive_root: Path
    ) -> Optional[Path]:
        """既存ファイルを集中アーカイブディレクトリに保存

        ホーム配下は ``<archive_root>/<ホームからの相対パス>``、ホーム外は
        ``<archive_root>/_root/<絶対パス>`` に配置する（パスを平坦化しないので衝突しない）。

        Returns:
            アーカイブしたファイルのパス。元ファイルが存在しない場合はNone。

        Raises:
            OSError: アーカイブに失敗した場合（呼び出し側は上書きを中止する）
        """
        if not file_path.exists():
            return None

        # ホームディレクトリからの相対パスを取得
        home = Path.home()
        try:
            if file_path.is_relative_to(home):
                relative_path = file_path.relative_to(home)
            else:
                # ホーム外のファイルは予約ディレクトリ配下に絶対パスをそのまま再現
                relative_path = Path(ARCHIVE_OUTSIDE_HOME_DIR).joinpath(
                    *file_path.parts[1:]
                )
        except Exception:
            # fallback: ファイル名のみ使用
            relative_path = file_path.name

        archive_file = archive_root / relative_path
        if os.path.lexists(archive_file):
            # 同じ実行内で既に使われた名前（_root 配下とホーム配下の衝突など）は上書きしない
            original = archive_file
            suffix = 1
            archive_file = original.with_name(f"{original.name}~{suffix}")
            while os.path.lexists(archive_file):
                suffix += 1
                archive_file = original.with_name(f"{original.name}~{suffix}")
            print(
                f"  Archived as {archive_file.relative_to(archive_root)} "
                "(name already used in this archive)"
            )
        try:
            archive_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file_path, archive_file)
        except OSError as e:
            raise OSError(f"Failed to archive {file_path}: {e}") from e
        return archive_file

    @staticmethod
    def _scan_limits(patterns: list[str]) -> tuple[tuple[str, ...], set[str]]:
        """Return literal directory prefixes and names matched at any depth.

        An empty prefix permits the entire tree. Exclusions cannot introduce
        candidates, but every positive re-inclusion must be considered.
        """
        prefixes: set[str] = set()
        names: set[str] = set()
        for pattern in patterns:
            if pattern.startswith("!"):
                continue
            if not GLOB_CHARS_PATTERN.search(pattern):
                names.add(os.path.normcase(pattern))
                continue
            parts = []
            for part in pattern.split("/")[:-1]:
                if GLOB_CHARS_PATTERN.search(part):
                    break
                parts.append(os.path.normcase(part))
            if not parts:
                return ("",), set()
            prefixes.add("/".join(parts) + "/")
        return tuple(prefixes), names

    def _walk_recursive(
        self,
        root: Path,
        skip_dirs: frozenset[str],
        patterns: list[str],
    ) -> Generator[Path, None, None]:
        """Walk directory tree, pruning skip_dirs in-place for performance.

        Unlike rglob("*"), this uses os.walk with topdown=True to prune
        directories before descending into them, avoiding traversal of
        large irrelevant subtrees (e.g., node_modules, .git).

        Only yields regular files and symlinks to files. Special file types
        (sockets, named pipes, device files) are silently skipped as they
        cannot be meaningfully backed up.
        """
        prefixes, names = self._scan_limits(patterns)
        for dirpath, dirnames, filenames in os.walk(root, topdown=True):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            if patterns and prefixes != ("",):
                relative = Path(dirpath).relative_to(root)
                parent = "/".join(map(os.path.normcase, relative.parts))
                parent = parent + "/" if parent else ""
                if not parent.startswith(prefixes):
                    if not names:
                        dirnames[:] = [
                            d
                            for d in dirnames
                            if any(
                                prefix.startswith(parent + os.path.normcase(d) + "/")
                                for prefix in prefixes
                            )
                        ]
                    filenames = [f for f in filenames if os.path.normcase(f) in names]
            for filename in filenames:
                filepath = Path(dirpath) / filename
                if filepath.is_file():
                    yield filepath

    def collect_target_files(
        self,
        target,
        match_result: Optional[PatternMatchResult] = None,
        rejected: list[tuple[str, str]] | None = None,
    ) -> Generator[Tuple[Path, str], None, None]:
        """
        対象ファイルを収集（negation pattern + re-inclusion対応）

        パターンは順番に評価され、最後にマッチしたパターンの種類で判定。
        これによりre-inclusion（一度除外したものを再度含める）が可能。

        最適化: 相対パス指定（例: "app/.env"）はディレクトリ走査なしで
        直接ファイル存在確認を行う。

        Args:
            target: バックアップ対象の設定
            match_result: パターンマッチング結果を記録（dry-run出力用、省略可）
            rejected: バックアップ先がマシンディレクトリ外になるため扱わない
                direct pathを (direct_path, reason) で記録（省略可）

        Yields:
            (file_path, relative_path)のタプル
        """
        expanded_path = self.config_manager.expand_path(target.path)

        if not expanded_path.exists():
            print(f"Warning: Skipping non-existent path: {expanded_path}")
            return

        patterns = target.files or []

        # Separate direct paths from glob patterns for optimization
        direct_paths, glob_patterns = separate_direct_and_pattern_files(patterns)
        has_glob_patterns = bool(glob_patterns)

        # Track yielded paths to prevent duplicates
        yielded_paths: set[Path] = set()

        # === Phase 1: Direct path processing (no directory scan needed) ===
        for direct_path in direct_paths:
            # 設定検証と同じ判定で、バックアップ先が外に出るdirect pathは収集しない
            reason = direct_path_violation(expanded_path, direct_path)
            if reason:
                if rejected is not None:
                    rejected.append((direct_path, reason))
                continue

            # Normalize Windows backslashes to forward slashes
            normalized_path = direct_path.replace("\\", "/")
            file_path = expanded_path / normalized_path

            if not file_path.is_file():
                # File doesn't exist - silently skip
                continue

            if match_result:
                match_result.total_scanned += 1

            relative_path = Path(normalized_path)

            # Global blacklist check
            blacklist_match = self._check_blacklist_match(
                file_path, target, relative_path
            )
            if blacklist_match:
                if match_result:
                    match_result.blacklist_blocked.append(
                        (str(relative_path), blacklist_match)
                    )
                continue

            # filesリスト全体の順序評価（後続の "!" パターンで除外されうる）
            included, matched_pattern = evaluate_patterns_sequential(
                relative_path, patterns
            )
            if not included:
                if matched_pattern and match_result:
                    match_result.pattern_excluded.append(
                        (str(relative_path), matched_pattern)
                    )
                continue

            # Mark as yielded to prevent duplicates
            yielded_paths.add(file_path)

            if match_result:
                match_result.pattern_matched.append(
                    (str(relative_path), f"direct:{direct_path}")
                )
                match_result.would_backup += 1

            yield file_path, str(relative_path)

        # === Phase 2: Glob pattern processing ===
        # Skip if no glob patterns and we have direct paths (all processed above)
        if not has_glob_patterns and direct_paths:
            return

        if target.recursive:
            # 再帰的にファイルを収集（skip_dirsでディレクトリ刈り込み）
            skip_dirs = frozenset(self.config_manager.config.skip_dirs)
            # A direct lookup through a missing directory can fail even when
            # the normalized path matches during sequential pattern evaluation.
            if any(".." in p.replace("\\", "/").split("/") for p in direct_paths):
                glob_patterns = []
            candidates = self._walk_recursive(expanded_path, skip_dirs, glob_patterns)
        else:
            # 非再帰モード: 指定されたディレクトリ直下のファイルのみ
            candidates = (p for p in expanded_path.iterdir() if p.is_file())

        for file_path in candidates:
            # Skip if already processed as direct path
            if file_path in yielded_paths:
                continue

            if match_result:
                match_result.total_scanned += 1

            relative_path = file_path.relative_to(expanded_path)

            decision, matched_pattern = self._classify_scanned_file(
                file_path, relative_path, patterns, target
            )

            if decision == DECISION_BLACKLISTED:
                if match_result:
                    match_result.blacklist_blocked.append(
                        (str(relative_path), matched_pattern)
                    )
                continue

            if decision == DECISION_EXCLUDED:
                if matched_pattern and match_result:
                    # 除外パターンにマッチした場合のみ記録
                    match_result.pattern_excluded.append(
                        (str(relative_path), matched_pattern)
                    )
                continue

            # File passed all filters
            if match_result:
                match_result.pattern_matched.append(
                    (str(relative_path), matched_pattern)
                )
                match_result.would_backup += 1

            yield file_path, str(relative_path)

    def _classify_scanned_file(
        self,
        file_path: Path,
        relative_path: Path,
        patterns: list[str],
        target: Any,
    ) -> tuple[str, str | None]:
        """走査で見つかったファイルを収集するかを設定パターンで判定（backup/cleanup共通）

        評価順序:
        1. グローバルblacklist（上書き不可）
        2. filesリスト全体の順序評価（最後にマッチしたパターンが勝つ、re-inclusion対応）
        3. パターンが空の場合、再帰モードは全ファイル収集、非再帰モードは何も収集しない

        Args:
            file_path: チェック対象のファイルパス（絶対パス）
            relative_path: targetのpathからの相対パス
            patterns: targetのfilesリスト全体（direct pathを含む）
            target: 対象のTarget設定（再帰モードとencrypt_filesを参照）

        Returns:
            (decision, matched_pattern)。decisionは DECISION_INCLUDED /
            DECISION_BLACKLISTED / DECISION_EXCLUDED のいずれか。
        """
        recursive = target.recursive
        blacklist_match = self._check_blacklist_match(file_path, target, relative_path)
        if blacklist_match:
            return DECISION_BLACKLISTED, blacklist_match

        default_pattern = "**/*" if recursive else "*"

        if patterns:
            included, matched_pattern = evaluate_patterns_sequential(
                relative_path, patterns
            )
            if not included:
                return DECISION_EXCLUDED, matched_pattern
            return DECISION_INCLUDED, matched_pattern or default_pattern

        if recursive:
            return DECISION_INCLUDED, default_pattern

        return DECISION_EXCLUDED, None

    def _check_blacklist_match(
        self,
        file_path: Path,
        target: Any = None,
        relative_path: Path | None = None,
    ) -> Optional[str]:
        """
        ファイルがblacklist（または暗号化無効時の暗号化対象）にマッチするかチェック

        Args:
            file_path: チェック対象のファイルパス
            target: 対象のTarget設定（target.encrypt_filesの判定に使用）
            relative_path: targetのpathからの相対パス

        Returns:
            マッチしたパターン、マッチしない場合はNone
        """
        if self.config_manager.should_exclude(file_path, target, relative_path):
            # マッチしたパターンを特定
            file_name = file_path.name
            blacklist = self.config_manager.config.blacklist
            for pattern in blacklist:
                if "*" in pattern or "?" in pattern:
                    if fnmatch.fnmatch(file_name, pattern):
                        return pattern
                else:
                    if pattern == file_name:
                        return pattern
            # パス（ホーム相対・target相対）でマッチしたパターン
            for pattern in blacklist:
                if matches_any_pattern(file_path, [pattern], relative_path):
                    return pattern
            return "blacklist"
        return None

    def backup_files(
        self,
        machine_name: str,
        dry_run: bool = False,
        verbose: bool = False,
        *,
        preview_state: PreviewState | None = None,
    ) -> Dict[str, List[str]]:
        """Back up files, optionally capturing or checking a browser preview."""
        seen_operations: set[tuple[Path, Path, Path]] = set()
        if preview_state is not None and not dry_run:
            preview_state.verify_all()
        # Restore後の誤判定を防ぐため、比較キャッシュを毎回リセットする
        self.file_comparison_manager.clear_caches()

        backup_dir = self.get_backup_dir(machine_name)
        results = {
            "copied": [],
            "added": [],
            "skipped": [],
            "unchanged": [],
            "errors": [],
            "cleaned": [],
            # Machine-relative paths distinguish equal filenames across targets.
            "created_paths": [],
            "updated_paths": [],
            "unchanged_paths": [],
        }

        print(
            f"Starting backup for machine: {Fore.CYAN}{machine_name}{Style.RESET_ALL}"
        )
        if dry_run:
            print(
                f"{Fore.YELLOW}DRY RUN MODE - No files will be copied{Style.RESET_ALL}"
            )

        if not dry_run:
            backup_dir.mkdir(exist_ok=True)

        for target in self.config_manager.config.targets:
            expanded_path = self.config_manager.expand_path(target.path)

            # パターン情報の表示
            include_patterns, exclude_patterns = separate_patterns(target.files or [])
            if verbose:
                print(f"\nProcessing: {Fore.GREEN}{expanded_path}{Style.RESET_ALL}")
            if verbose and dry_run and (include_patterns or exclude_patterns):
                print(
                    f"   Patterns: {len(include_patterns)} inclusion, {len(exclude_patterns)} exclusion"
                )

            # バックアップ先のベースディレクトリを決定
            backup_subdir = target_backup_subdir(expanded_path)

            # dry-run時はパターンマッチング結果を収集
            match_result = PatternMatchResult() if dry_run else None
            rejected_direct_paths: list[tuple[str, str]] = []

            # ファイルをコピー
            for source_file, relative_path in self.collect_target_files(
                target, match_result, rejected_direct_paths
            ):
                # リポジトリ側では".."を辿らない: 字句的に正規化した宛先だけを
                # 検査・stale削除・ディレクトリ作成・比較・書き込みに使う
                dest_file = backup_dir / backup_relative_destination(
                    backup_subdir, relative_path
                )

                # バックアップ先はマシンディレクトリ内に限る（設定検証をすり抜けた場合の多層防御）
                if not is_within_directory(dest_file, backup_dir):
                    self._reject_destination(
                        relative_path,
                        f"backup destination is outside {backup_dir}",
                        dry_run,
                        results,
                    )
                    continue

                # システム保護ファイルチェック
                if self.is_system_protected_path(source_file):
                    print(f"  System protected (skipped): {relative_path}")
                    results["skipped"].append(f"System protected: {relative_path}")
                    continue

                # ファイルサイズ制限（パターン判定ではないため収集後に判定する）
                if self.config_manager.is_file_too_large(source_file):
                    limit_mb = self.config_manager.config.max_file_size_mb
                    size_mb = self.config_manager.get_file_size_mb(source_file)
                    print(
                        f"  {Fore.YELLOW}Warning: Skipped (exceeds {limit_mb}MB limit): "
                        f"{relative_path} ({size_mb:.1f}MB){Style.RESET_ALL}"
                    )
                    results["skipped"].append(
                        f"Exceeds {limit_mb}MB limit: {relative_path} ({size_mb:.1f}MB)"
                    )
                    continue

                # ファイルが暗号化対象かどうかを判定（target.encrypt_filesを優先）
                will_encrypt = self.config_manager.should_encrypt_file(
                    source_file, target, Path(relative_path)
                )
                if will_encrypt:
                    dest_file = dest_file.with_suffix(dest_file.suffix + ".enc")

                # Stale counterpart (encryption status changed)
                if will_encrypt:
                    stale_file = dest_file.parent / dest_file.name.removesuffix(".enc")
                else:
                    stale_file = dest_file.parent / (dest_file.name + ".enc")

                # 書き込み先とstale削除対象が、リポジトリ内のシンボリックリンクや
                # ディレクトリ経由でマシンディレクトリ外に及ばないこと
                # （親ディレクトリ作成・stale削除・書き込みの前に判定）
                violation = destination_violation(
                    dest_file, backup_dir
                ) or destination_violation(stale_file, backup_dir, allow_symlink=True)
                if violation:
                    self._reject_destination(
                        relative_path,
                        f"backup destination {violation} ({backup_dir})",
                        dry_run,
                        results,
                    )
                    continue

                if preview_state is not None:
                    paths = (source_file, dest_file, stale_file)
                    if paths in seen_operations:
                        continue
                    seen_operations.add(paths)
                    if dry_run:
                        preview_state.capture(*paths)
                    else:
                        try:
                            preview_state.verify(*paths)
                        except (OSError, ValueError) as exc:
                            results["errors"].append(str(exc))
                            continue

                if stale_file.exists():
                    stale_relative = stale_file.relative_to(backup_dir)
                    stale_kind = "plaintext" if will_encrypt else "encrypted"
                    if not dry_run:
                        stale_file.unlink()
                        print(f"  Cleanup: removed stale {stale_kind} {stale_relative}")
                    else:
                        print(
                            f"  Cleanup: would remove stale {stale_kind} {stale_relative}"
                        )
                    results["cleaned"].append(str(stale_relative))

                # 既存ファイルとの比較
                comparison_result = self.file_comparison_manager.are_files_identical(
                    source_file,
                    dest_file,
                    ComparisonMethod.COMPREHENSIVE,
                    self.config_manager,
                )
                files_identical = comparison_result.identical

                repo_path = str(dest_file.relative_to(backup_dir))
                if files_identical:
                    if verbose:
                        print(f"Unchanged (skipped): {relative_path}")
                    results["unchanged"].append(str(relative_path))
                    results["unchanged_paths"].append(repo_path)
                    continue

                # コピー前に判定（リポジトリへの新規追加か既存更新か）
                is_new_file = not dest_file.exists()

                try:
                    if not dry_run:
                        dest_file.parent.mkdir(parents=True, exist_ok=True)

                        # 暗号化チェック
                        if will_encrypt:
                            if self.encryption_manager:
                                # 暗号化してコピー
                                with open(source_file, "rb") as src:
                                    data = src.read()
                                encrypted_data = self.encryption_manager.encrypt_data(
                                    data
                                )
                                with open(dest_file, "wb") as dst:
                                    dst.write(encrypted_data)
                                print(f"  Encrypted: {relative_path}")
                            else:
                                error_msg = f"Encryption enabled but no key available for {source_file}"
                                print(f"  Error: {error_msg}")
                                results["errors"].append(error_msg)
                                continue
                        else:
                            # 通常のコピー
                            shutil.copy2(source_file, dest_file)
                            print(f"Copied: {relative_path}")
                    else:
                        # dry-run時の表示
                        if will_encrypt:
                            print(f"  Would encrypt: {relative_path}")
                        else:
                            print(f"Would copy: {relative_path}")

                    results["copied"].append(str(relative_path))
                    if is_new_file:
                        results["added"].append(str(relative_path))
                        results["created_paths"].append(repo_path)
                    else:
                        results["updated_paths"].append(repo_path)

                except Exception as e:
                    error_msg = f"Error processing {source_file}: {e}"
                    print(f"  Error: {error_msg}")
                    results["errors"].append(error_msg)

            for direct_path, reason in rejected_direct_paths:
                self._reject_destination(
                    direct_path, f"invalid direct path ({reason})", dry_run, results
                )

            # dry-run時にパターンマッチング結果のサマリーを表示
            if dry_run and match_result:
                self._print_pattern_match_summary(match_result)

        return results

    def _reject_destination(
        self,
        relative_path: str,
        reason: str,
        dry_run: bool,
        results: dict[str, list[str]],
    ) -> None:
        """バックアップ先の安全性検査に失敗したファイルをエラーとして報告"""
        action = "Would reject" if dry_run else "Rejected"
        error_msg = f"{action} {relative_path}: {reason}"
        print(f"  Error: {error_msg}")
        results["errors"].append(error_msg)

    def _print_pattern_match_summary(self, match_result: PatternMatchResult) -> None:
        """パターンマッチング結果のサマリーを表示（dry-run用）"""
        # Blacklist blocked
        if match_result.blacklist_blocked:
            print(f"\n   {Fore.RED}Blacklist blocked:{Style.RESET_ALL}")
            for file_path, pattern in match_result.blacklist_blocked[:5]:
                print(f"      • {file_path} (matched: {pattern})")
            if len(match_result.blacklist_blocked) > 5:
                print(f"      ... and {len(match_result.blacklist_blocked) - 5} more")

        # Pattern excluded
        if match_result.pattern_excluded:
            print(f"\n   {Fore.YELLOW}Excluded by pattern:{Style.RESET_ALL}")
            for file_path, pattern in match_result.pattern_excluded[:5]:
                print(f"      • {file_path} (matched: {pattern})")
            if len(match_result.pattern_excluded) > 5:
                print(f"      ... and {len(match_result.pattern_excluded) - 5} more")

        # Summary statistics
        print(f"\n   {Fore.CYAN}Summary:{Style.RESET_ALL}")
        print(f"      • Total files scanned: {match_result.total_scanned}")
        print(f"      • Blacklist blocked: {len(match_result.blacklist_blocked)}")
        print(f"      • Pattern matched: {len(match_result.pattern_matched)}")
        print(f"      • Pattern excluded: {len(match_result.pattern_excluded)}")
        print(f"      • Would backup: {match_result.would_backup}")

    def restore_files(
        self,
        machine_name: str,
        target_machine: Optional[str] = None,
        dry_run: bool = False,
        file_patterns: Optional[List[str]] = None,
        *,
        exact: bool = False,
    ) -> Dict[str, List[str]]:
        """ファイルを復元

        Args:
            machine_name: 復元元のマシン名
            target_machine: 復元先のマシン名（省略時は現在のマシン）
            dry_run: ドライランモード
            file_patterns: 特定ファイルのみ復元する場合のパターンリスト
                          Noneの場合は全ファイルを復元
            exact: リポジトリ内の相対パスを完全一致で復元する
        """
        if exact and not file_patterns:
            raise ValueError("Exact restore requires a file selection")
        backup_dir = self.get_backup_dir(machine_name)
        current_machine = target_machine or self.config_manager.get_machine_name()

        results = {"restored": [], "backed_up": [], "unchanged": [], "errors": []}

        if not backup_dir.exists():
            raise FileNotFoundError(f"Backup directory not found: {backup_dir}")

        # 復元モードの判定と表示
        if file_patterns:
            print(
                f"Selectively restoring from {Fore.CYAN}{machine_name}{Style.RESET_ALL} → {Fore.CYAN}{current_machine}{Style.RESET_ALL}"
            )
        else:
            print(
                f"Restoring {Fore.CYAN}{machine_name}{Style.RESET_ALL} → {Fore.CYAN}{current_machine}{Style.RESET_ALL}"
            )

        if dry_run:
            print(
                f"{Fore.YELLOW}DRY RUN MODE - No files will be restored{Style.RESET_ALL}"
            )

        # アーカイブルートは必要になった時に作成（遅延作成）
        restore_archive_root = None
        # この実行で作成したディレクトリ（復号化した平文の親の権限調整に使用）
        created_dirs: set[Path] = set()

        if file_patterns:
            # 特定ファイル復元モード
            restore_archive_root = self._restore_specific_files_impl(
                backup_dir,
                file_patterns,
                restore_archive_root,
                dry_run,
                results,
                created_dirs,
                exact=exact,
            )
        else:
            # 全ファイル復元モード
            restore_archive_root = self._restore_all_files_impl(
                backup_dir, restore_archive_root, dry_run, results, created_dirs
            )

        # 実際にアーカイブしたファイルがある場合のみメッセージ表示
        if restore_archive_root and not dry_run:
            if results["backed_up"]:
                print(
                    f"Existing files were archived to: {Fore.YELLOW}{restore_archive_root}{Style.RESET_ALL}"
                )
            elif not any(restore_archive_root.iterdir()):
                # アーカイブに失敗して空のまま残った実行ディレクトリは片付ける
                restore_archive_root.rmdir()

        return results

    def _restore_all_files_impl(
        self,
        backup_dir: Path,
        restore_archive_root: Optional[Path],
        dry_run: bool,
        results: Dict[str, List[str]],
        created_dirs: set[Path] | None = None,
    ) -> Optional[Path]:
        """全ファイル復元の実装"""
        for target in self.config_manager.config.targets:
            expanded_path = self.config_manager.expand_path(target.path)

            # バックアップ元のベースディレクトリを決定
            base_backup_dir = backup_dir / target_backup_subdir(expanded_path)

            if not base_backup_dir.exists():
                continue

            print(f"\nRestoring to: {Fore.GREEN}{expanded_path}{Style.RESET_ALL}")

            # ファイルを復元
            for backup_file in base_backup_dir.rglob("*"):
                if not backup_file.is_file():
                    continue

                relative_path = backup_file.relative_to(base_backup_dir)
                dest_file = expanded_path / relative_path

                # 暗号化ファイルの場合は .enc を除いた実際の復元先パスを取得
                actual_dest_file = (
                    dest_file.with_suffix("")
                    if backup_file.suffix == ".enc"
                    else dest_file
                )

                # bit-perfect比較でファイルが同一かチェック
                if self._is_file_unchanged_for_restore(
                    backup_file, actual_dest_file, relative_path
                ):
                    results["unchanged"].append(str(relative_path))
                    continue

                try:
                    if not dry_run:
                        # 既存ファイルのアーカイブ（必要な時にアーカイブルート作成）
                        restore_archive_root = self._archive_restore_destination(
                            actual_dest_file, restore_archive_root, results
                        )

                        # ディレクトリ作成（復号化した平文の親は所有者のみ）
                        self._prepare_output_parent(
                            dest_file,
                            private=backup_file.suffix == ".enc",
                            created_dirs=created_dirs,
                        )

                        # 暗号化ファイルの復号化チェック
                        if backup_file.suffix == ".enc":
                            if self.encryption_manager:
                                # 復号化して復元
                                try:
                                    with open(backup_file, "rb") as src:
                                        encrypted_data = src.read()
                                    decrypted_data = (
                                        self.encryption_manager.decrypt_data(
                                            encrypted_data
                                        )
                                    )

                                    # .encを除いた元のファイル名で保存
                                    actual_dest = dest_file.with_suffix("")
                                    write_private_file(actual_dest, decrypted_data)
                                    print(
                                        f"  {'Would decrypt' if dry_run else 'Decrypted'}: {relative_path}"
                                    )
                                except Exception as e:
                                    error_msg = f"Error decrypting {backup_file}: {e}"
                                    print(f"  Error: {error_msg}")
                                    results["errors"].append(error_msg)
                                    continue
                            else:
                                error_msg = f"Encrypted file found but no decryption key for {backup_file}"
                                print(f"  Error: {error_msg}")
                                results["errors"].append(error_msg)
                                continue
                        else:
                            # 通常のコピー
                            shutil.copy2(backup_file, dest_file)
                            print(
                                f"{'Would restore' if dry_run else 'Restored'}: {relative_path}"
                            )
                    else:
                        # dry-run時の表示
                        if backup_file.suffix == ".enc":
                            print(f"  Would decrypt: {relative_path}")
                        else:
                            print(f"Would restore: {relative_path}")

                    results["restored"].append(str(relative_path))

                except Exception as e:
                    error_msg = f"Error restoring {backup_file}: {e}"
                    print(f"  Error: {error_msg}")
                    results["errors"].append(error_msg)

        return restore_archive_root

    def _restore_specific_files_impl(
        self,
        backup_dir: Path,
        file_patterns: List[str],
        restore_archive_root: Optional[Path],
        dry_run: bool,
        results: Dict[str, List[str]],
        created_dirs: set[Path] | None = None,
        *,
        exact: bool = False,
    ) -> Optional[Path]:
        """特定ファイル復元の実装"""
        # ファイルパターンにマッチするバックアップファイルを検索
        matching_files = []
        for pattern in file_patterns:
            if exact:
                source, _ = restore_pair(self, backup_dir, pattern)
                matching_files.append((source, source.relative_to(backup_dir)))
                continue
            # パターンを正規化（先頭の./や/を除去）
            clean_pattern = pattern.lstrip("./")

            # バックアップディレクトリ内でマッチするファイルを検索
            for backup_file in backup_dir.rglob("*"):
                if not backup_file.is_file():
                    continue

                relative_path = backup_file.relative_to(backup_dir)
                file_path_str = str(relative_path)

                # パターンマッチング（完全一致、部分一致、ワイルドカード）
                if (
                    file_path_str == clean_pattern
                    or file_path_str.endswith(clean_pattern)
                    or clean_pattern in file_path_str
                ):
                    matching_files.append((backup_file, relative_path))
                elif "*" in clean_pattern:
                    if fnmatch.fnmatch(file_path_str, clean_pattern):
                        matching_files.append((backup_file, relative_path))

        if not matching_files:
            print(
                f"{Fore.YELLOW}Warning: No files found matching patterns: {', '.join(file_patterns)}{Style.RESET_ALL}"
            )
            return

        print(f"Found {len(matching_files)} matching files:")
        for _, rel_path in matching_files:
            print(f"  • {rel_path}")

        # マッチしたファイルを復元
        for backup_file, relative_path in matching_files:
            try:
                # 復元先のパスを決定
                home_path = Path.home()

                # 相対パスから実際の復元先パスを構築
                if str(relative_path).startswith("."):
                    # ドットファイル（ホームディレクトリ直下）
                    dest_file = home_path / relative_path
                else:
                    # 設定ディレクトリ内のファイル
                    dest_file = home_path / relative_path

                # 暗号化ファイルの場合は .enc を除いた実際の復元先パスを取得
                actual_dest_file = (
                    dest_file.with_suffix("")
                    if backup_file.suffix == ".enc"
                    else dest_file
                )

                # bit-perfect比較でファイルが同一かチェック
                if self._is_file_unchanged_for_restore(
                    backup_file, actual_dest_file, relative_path
                ):
                    results["unchanged"].append(str(relative_path))
                    continue

                if not dry_run:
                    # 既存ファイルのアーカイブ（必要な時にアーカイブルート作成）
                    restore_archive_root = self._archive_restore_destination(
                        actual_dest_file, restore_archive_root, results
                    )

                    # ディレクトリ作成（復号化した平文の親は所有者のみ）
                    self._prepare_output_parent(
                        dest_file,
                        private=backup_file.suffix == ".enc",
                        created_dirs=created_dirs,
                    )

                    # 暗号化ファイルの復号化チェック
                    if backup_file.suffix == ".enc":
                        if self.encryption_manager:
                            try:
                                with open(backup_file, "rb") as src:
                                    encrypted_data = src.read()
                                decrypted_data = self.encryption_manager.decrypt_data(
                                    encrypted_data
                                )

                                # .encを除いた元のファイル名で保存
                                write_private_file(actual_dest_file, decrypted_data)
                                print(f"  Decrypted and restored: {relative_path}")
                            except Exception as e:
                                error_msg = f"Error decrypting {backup_file}: {e}"
                                print(f"  Error: {error_msg}")
                                results["errors"].append(error_msg)
                                continue
                        else:
                            error_msg = f"Encrypted file found but no decryption key for {backup_file}"
                            print(f"  Error: {error_msg}")
                            results["errors"].append(error_msg)
                            continue
                    else:
                        # 通常のコピー
                        shutil.copy2(backup_file, dest_file)
                        print(f"Restored: {relative_path}")
                else:
                    # dry-run時の表示
                    if backup_file.suffix == ".enc":
                        print(f"  Would decrypt and restore: {relative_path}")
                    else:
                        print(f"Would restore: {relative_path}")

                results["restored"].append(str(relative_path))

            except Exception as e:
                error_msg = f"Error restoring {backup_file}: {e}"
                print(f"  Error: {error_msg}")
                results["errors"].append(error_msg)

        return restore_archive_root

    def restore_specific_files(
        self,
        machine_name: str,
        file_patterns: List[str],
        target_machine: Optional[str] = None,
        dry_run: bool = False,
        *,
        exact: bool = False,
    ) -> Dict[str, List[str]]:
        """特定のファイルのみを復元（後方互換性のため維持）

        Note: このメソッドは後方互換性のために残されています。
        新しいコードでは restore_files(file_patterns=patterns) を使用してください。
        """
        # 新しい統一されたrestore_filesメソッドを呼び出し
        return self.restore_files(
            machine_name=machine_name,
            target_machine=target_machine,
            dry_run=dry_run,
            file_patterns=file_patterns,
            exact=exact,
        )

    def export_file(
        self,
        machine_name: str,
        file_pattern: str,
        output_path: str,
        decrypt: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, str]:
        """ファイルをエクスポート（復号化してデスクトップなど任意の場所に保存）"""
        backup_dir = self.get_backup_dir(machine_name)

        if not backup_dir.exists():
            raise FileNotFoundError(f"Backup directory not found: {backup_dir}")

        # パターンにマッチするファイルを検索
        clean_pattern = file_pattern.lstrip("./")
        matching_file = None

        for backup_file in backup_dir.rglob("*"):
            if not backup_file.is_file():
                continue

            relative_path = backup_file.relative_to(backup_dir)
            file_path_str = str(relative_path)

            if (
                file_path_str == clean_pattern
                or file_path_str.endswith(clean_pattern)
                or clean_pattern in file_path_str
            ):
                matching_file = backup_file
                break
            elif "*" in clean_pattern:
                if fnmatch.fnmatch(file_path_str, clean_pattern):
                    matching_file = backup_file
                    break

        if not matching_file:
            raise FileNotFoundError(f"No file found matching pattern: {file_pattern}")

        output_file = Path(output_path)
        result = {
            "source": str(matching_file.relative_to(backup_dir)),
            "destination": str(output_file),
            "encrypted": matching_file.suffix == ".enc",
            "decrypted": False,
        }

        print(
            f"Exporting {Fore.CYAN}{result['source']}{Style.RESET_ALL} → {Fore.GREEN}{output_file}{Style.RESET_ALL}"
        )

        if dry_run:
            print(
                f"{Fore.YELLOW}DRY RUN MODE - File will not be exported{Style.RESET_ALL}"
            )
            if result["encrypted"] and decrypt:
                print(f"Would decrypt: {result['source']}")
            return result

        try:
            # 出力ディレクトリを作成（復号化した平文の親は所有者のみ）
            self._prepare_output_parent(
                output_file, private=result["encrypted"] and decrypt
            )

            if result["encrypted"] and decrypt:
                # 暗号化ファイルを復号化してエクスポート
                if self.encryption_manager:
                    with open(matching_file, "rb") as src:
                        encrypted_data = src.read()
                    decrypted_data = self.encryption_manager.decrypt_data(
                        encrypted_data
                    )

                    write_private_file(output_file, decrypted_data)

                    result["decrypted"] = True
                    print(f"  Decrypted and exported: {output_file}")
                else:
                    raise ValueError(
                        "Encrypted file found but no decryption key available"
                    )
            else:
                # 通常のコピー（暗号化ファイルもそのまま）
                shutil.copy2(matching_file, output_file)
                print(f"Exported: {output_file}")

            return result

        except Exception as e:
            raise RuntimeError(f"Failed to export file: {e}")

    def compare_files(self, machine1: str, machine2: str) -> List[FileDiff]:
        """2つのマシンの設定ファイルを比較"""
        backup_dir1 = self.get_backup_dir(machine1)
        backup_dir2 = self.get_backup_dir(machine2)

        if not backup_dir1.exists():
            raise FileNotFoundError(f"Backup directory not found: {backup_dir1}")
        if not backup_dir2.exists():
            raise FileNotFoundError(f"Backup directory not found: {backup_dir2}")

        # 全ファイルのリストを作成
        files1 = {
            str(f.relative_to(backup_dir1)): f
            for f in backup_dir1.rglob("*")
            if f.is_file()
        }
        files2 = {
            str(f.relative_to(backup_dir2)): f
            for f in backup_dir2.rglob("*")
            if f.is_file()
        }

        all_files = set(files1.keys()) | set(files2.keys())
        diffs = []

        for file_path in sorted(all_files):
            file1 = files1.get(file_path)
            file2 = files2.get(file_path)

            if file1 and file2:
                # 両方に存在 - 内容比較
                comparison_result = self.file_comparison_manager.are_files_identical(
                    file1, file2, ComparisonMethod.BINARY
                )
                if comparison_result.identical:
                    status = "unchanged"
                    diff_lines = None
                else:
                    status = "modified"
                    diff_lines = self._generate_diff(file1, file2, file_path)
            elif file1:
                # machine1のみに存在
                status = "deleted"
                diff_lines = None
            else:
                # machine2のみに存在
                status = "added"
                diff_lines = None

            diffs.append(
                FileDiff(
                    path=file_path,
                    status=status,
                    source_file=FileInfo(file1, file_path, file1 is not None)
                    if file1
                    else None,
                    target_file=FileInfo(file2, file_path, file2 is not None)
                    if file2
                    else None,
                    diff_lines=diff_lines,
                )
            )

        return diffs

    def _files_identical(self, file1: Path, file2: Path) -> bool:
        """2つのファイルが同一かチェック"""
        try:
            with open(file1, "rb") as f1, open(file2, "rb") as f2:
                return f1.read() == f2.read()
        except Exception:
            return False

    def _calculate_file_hash(self, file_path: Path) -> Optional[str]:
        """ファイルのSHA256ハッシュを計算"""
        try:
            hash_sha256 = hashlib.sha256()
            with open(file_path, "rb") as f:
                for chunk in iter(lambda: f.read(8192), b""):
                    hash_sha256.update(chunk)
            return hash_sha256.hexdigest()
        except Exception:
            return None

    def analyze_file_status(
        self,
        local_path: Path,
        backup_path: Path,
        local_mtime: float = None,
        backup_mtime: float = None,
    ) -> Dict[str, Any]:
        """ファイルの状態を包括的に分析

        Args:
            local_path: ローカルファイルのパス
            backup_path: バックアップファイルのパス
            local_mtime: ローカルファイルの変更時刻（省略時は自動取得）
            backup_mtime: バックアップファイルの変更時刻（省略時は自動取得）

        Returns:
            Dict containing:
                - exists: ローカルファイルが存在するか
                - changed: ファイルに変更があるか（ハッシュベース）
                - change_type: 'ahead', 'behind', None
                - time_diff: 時刻差分（秒）
                - local_mtime: ローカルファイルの変更時刻
                - backup_mtime: バックアップファイルの変更時刻
        """
        result = {
            "exists": local_path.exists(),
            "changed": False,
            "change_type": None,
            "time_diff": 0,
            "local_mtime": local_mtime,
            "backup_mtime": backup_mtime,
        }

        if not result["exists"]:
            return result

        # mtimeの取得（引数で渡されていない場合）
        if local_mtime is None:
            result["local_mtime"] = local_path.stat().st_mtime
        if backup_mtime is None and backup_path.exists():
            result["backup_mtime"] = backup_path.stat().st_mtime

        # ファイル関係分析を使用
        relationship_analysis = self.file_comparison_manager.analyze_file_relationship(
            local_path,
            backup_path,
            result["local_mtime"],
            result["backup_mtime"],
            self.config_manager,
        )
        result["changed"] = relationship_analysis.changed

        # relationship_analysisから追加情報を取得
        result["change_type"] = relationship_analysis.change_type
        result["time_diff"] = relationship_analysis.time_diff

        return result

    def _are_files_identical_by_hash(self, source_file: Path, dest_file: Path) -> bool:
        """ハッシュベースでファイルが同一かチェック（暗号化ファイル対応）"""
        if not dest_file.exists():
            return False

        try:
            # 両方のファイルサイズが0の場合は同一とみなす
            if source_file.stat().st_size == 0 and dest_file.stat().st_size == 0:
                return True

            # 通常ファイル同士の比較
            if not dest_file.name.endswith(".enc"):
                source_hash = self._calculate_file_hash(source_file)
                dest_hash = self._calculate_file_hash(dest_file)
                return source_hash is not None and source_hash == dest_hash

            # 暗号化ファイルの場合は元ファイルと暗号化後のファイルを比較
            # 暗号化されたファイルのハッシュは毎回変わるため、復号化して比較
            if self.encryption_manager and self.config_manager.should_encrypt(
                source_file
            ):
                try:
                    # 既存の暗号化ファイルを復号化
                    with open(dest_file, "rb") as f:
                        encrypted_data = f.read()
                    decrypted_data = self.encryption_manager.decrypt_data(
                        encrypted_data
                    )

                    # 元ファイルと復号化したデータを比較
                    with open(source_file, "rb") as f:
                        source_data = f.read()

                    return source_data == decrypted_data
                except Exception:
                    # 復号化に失敗した場合は異なるファイルとみなす
                    return False

            return False

        except Exception:
            return False

    def _generate_diff(self, file1: Path, file2: Path, filename: str) -> List[str]:
        """ファイルの差分を生成"""
        try:
            with open(file1, "r", encoding="utf-8") as f1:
                lines1 = f1.readlines()
            with open(file2, "r", encoding="utf-8") as f2:
                lines2 = f2.readlines()

            diff = difflib.unified_diff(
                lines1,
                lines2,
                fromfile=f"a/{filename}",
                tofile=f"b/{filename}",
                lineterm="",
            )

            return list(diff)
        except Exception as e:
            return [f"Error generating diff: {e}"]

    def print_diff_summary(self, diffs: List[FileDiff], machine1: str, machine2: str):
        """差分のサマリーを表示"""
        print(
            f"\n{Fore.CYAN}{machine1}{Style.RESET_ALL} -> "
            f"{Fore.CYAN}{machine2}{Style.RESET_ALL}"
        )

        added = [d for d in diffs if d.status == "added"]
        modified = [d for d in diffs if d.status == "modified"]
        deleted = [d for d in diffs if d.status == "deleted"]
        unchanged = [d for d in diffs if d.status == "unchanged"]

        print(
            f"  {len(unchanged)} unchanged, "
            f"{Fore.YELLOW}{len(modified)} modified{Style.RESET_ALL}, "
            f"{Fore.GREEN}+{len(added)}{Style.RESET_ALL}, "
            f"{Fore.RED}-{len(deleted)}{Style.RESET_ALL}"
        )

        # 詳細表示
        for diff in diffs:
            if diff.status == "unchanged":
                continue

            if diff.status == "added":
                print(f"\n{Fore.GREEN}+ {diff.path}{Style.RESET_ALL}")
            elif diff.status == "deleted":
                print(f"\n{Fore.RED}- {diff.path}{Style.RESET_ALL}")
            elif diff.status == "modified":
                print(f"\n{Fore.YELLOW}M {diff.path}{Style.RESET_ALL}")
                if diff.diff_lines:
                    for line in diff.diff_lines[:10]:  # 最初の10行のみ表示
                        if line.startswith("+"):
                            print(f"  {Fore.GREEN}{line}{Style.RESET_ALL}")
                        elif line.startswith("-"):
                            print(f"  {Fore.RED}{line}{Style.RESET_ALL}")
                        elif line.startswith("@@"):
                            print(f"  {Fore.CYAN}{line}{Style.RESET_ALL}")

                    if len(diff.diff_lines) > 10:
                        print(f"  ... ({len(diff.diff_lines) - 10} more lines)")

    def git_pull_repository(self, dry_run: bool = False) -> Dict[str, any]:
        """リポジトリでgit pullを実行"""
        return self.git_manager.pull_repository(dry_run=dry_run)

    def git_is_working_directory_clean(self) -> Dict[str, any]:
        """ワーキングディレクトリがクリーンかどうかを確認"""
        return self.git_manager.is_working_directory_clean()

    def git_status_summary(self) -> Dict[str, any]:
        """ワーキングツリーとupstreamの乖離サマリーを取得"""
        return self.git_manager.get_status_summary()

    def git_commit_push_repository(
        self, machine_name: str = None, dry_run: bool = False
    ) -> Dict[str, any]:
        """リポジトリでgit add <machine>, commit, pushを実行"""
        # マシン名が指定されていない場合は設定から取得
        if not machine_name:
            machine_name = self.config_manager.get_machine_name()

        return self.git_manager.commit_and_push_machine(machine_name, dry_run=dry_run)

    def cleanup_repository_files(
        self, machine_name: str, dry_run: bool = False
    ) -> Dict[str, List[str]]:
        """リポジトリから孤立ファイル・除外ファイル・暗号化ステータス変更による重複ファイルを削除

        検出対象（この順で判定）:
        1. 孤立ファイル: ローカルに存在しないファイル
        2. 除外ファイル: ローカルに存在するが、現在の設定パターン
           （targetのfiles、!除外、グローバルblacklist）ではバックアップされないファイル。
           どのtargetの範囲にも入らないファイルは対象外（保持）
        3. Staleファイル: 暗号化ステータス変更で不要になった旧形式ファイル
           (例: .envと.env.encの両方がリポジトリに存在する場合)

        Args:
            machine_name: 対象のマシン名
            dry_run: ドライランモード

        Returns:
            Dict: 削除されたファイルの情報

        Raises:
            ValueError: 指定されたマシンが現在のマシンではない場合
        """
        current_machine = self.config_manager.get_machine_name()
        if machine_name != current_machine:
            raise ValueError(
                f"Cleanup is only allowed for current machine. Current: {current_machine}, Requested: {machine_name}"
            )

        backup_dir = self.get_backup_dir(machine_name)
        results = {
            "deleted": [],
            "errors": [],
            "would_delete": [],  # dry-run時に使用
        }

        if not backup_dir.exists():
            raise FileNotFoundError(f"Backup directory not found: {backup_dir}")

        # 設定が空でないことを確認
        if not self.config_manager.config.targets:
            raise ValueError(
                "No targets configured. Cannot determine local file paths."
            )

        print(
            f"Cleaning up repository for machine: {Fore.CYAN}{machine_name}{Style.RESET_ALL}"
        )
        if dry_run:
            print(
                f"{Fore.YELLOW}DRY RUN MODE - No files will be deleted{Style.RESET_ALL}"
            )

        # リポジトリ内のファイルを確認
        orphaned_files = []
        excluded_files = []
        stale_files = []
        stale_checked = set()  # 重複検知済みペアを記録

        # パフォーマンス最適化: targetのマッピングと判定用情報を事前に構築
        target_mappings = self._build_target_mappings()
        target_scopes = self._build_target_scopes()

        for repo_file in backup_dir.rglob("*"):
            if not repo_file.is_file():
                continue

            # リポジトリ内の相対パス
            relative_path = repo_file.relative_to(backup_dir)

            # ローカルの対応するパスを構築
            local_file_path = self._construct_local_path_fast(
                relative_path, target_mappings
            )

            # 暗号化ファイルの場合は実際のファイル名を取得（.encを除去）
            actual_local_path = (
                local_file_path.with_suffix("")
                if repo_file.suffix == ".enc" and local_file_path.suffix == ".enc"
                else local_file_path.with_suffix("")
                if repo_file.suffix == ".enc"
                else local_file_path
            )

            encrypted_info = " [encrypted]" if repo_file.suffix == ".enc" else ""

            # このリポジトリパスへバックアップしうるtargetのうち、ローカルに存在する候補
            candidates = self._repo_file_candidates(
                repo_file, relative_path, target_scopes
            )

            # 未定義の環境変数を含むtargetが該当する場合は判定できないため、どの規則でも削除しない
            if any(scope.unresolved for scope, _path in candidates):
                if dry_run:
                    print(
                        f"Kept: {relative_path}{encrypted_info} "
                        f"(target has undefined environment variables)"
                    )
                continue

            existing = [(scope, path) for scope, path in candidates if path.exists()]
            if existing:
                actual_local_path = existing[0][1]

            # ローカルファイルが存在しない場合は孤立ファイル
            # （どのtargetにも該当しない場合は従来のホーム直下へのフォールバックで判定）
            is_orphaned = not existing if candidates else not actual_local_path.exists()
            if is_orphaned:
                orphaned_files.append((repo_file, relative_path, actual_local_path))
                print(
                    f"  Orphaned: {relative_path}{encrypted_info} (local: {actual_local_path})"
                )
                continue

            verdicts = [
                (scope, path, self._evaluate_target_scope(scope, path))
                for scope, path in existing
            ]

            # 現在の設定ではバックアップされないファイル
            excluded, matched_pattern = self._detect_config_exclusion(verdicts)
            if excluded:
                excluded_files.append((repo_file, relative_path))
                pattern_info = (
                    f", matched: {matched_pattern}" if matched_pattern else ""
                )
                print(
                    f"  Excluded: {relative_path}{encrypted_info} "
                    f"(no longer matched by config{pattern_info})"
                )
                continue

            # Stale counterpart検知: 暗号化ステータス変更による重複
            stale_counterpart = self._detect_stale_counterpart(
                repo_file, backup_dir, stale_checked, verdicts
            )
            if stale_counterpart:
                stale_file, stale_relative, reason = stale_counterpart
                stale_files.append((stale_file, stale_relative, reason))
            elif dry_run:
                print(
                    f"Exists: {relative_path}{encrypted_info} (local: {actual_local_path})"
                )

        # 結果を統合して表示
        files_to_delete = []

        if orphaned_files:
            print(
                f"\n{Fore.YELLOW}Found {len(orphaned_files)} orphaned file(s){Style.RESET_ALL}"
            )
            files_to_delete.extend((f, rp, "orphaned") for f, rp, _ in orphaned_files)

        if excluded_files:
            print(
                f"\n{Fore.YELLOW}Found {len(excluded_files)} excluded file(s) "
                f"(no longer backed up by current config){Style.RESET_ALL}"
            )
            files_to_delete.extend((f, rp, "excluded") for f, rp in excluded_files)

        # 除外ファイルとして既に削除予定のものはstaleとして二重計上しない
        scheduled = {f for f, _, _ in files_to_delete}
        stale_files = [entry for entry in stale_files if entry[0] not in scheduled]

        if stale_files:
            print(
                f"\n{Fore.YELLOW}Found {len(stale_files)} stale file(s) "
                f"(encryption status changed){Style.RESET_ALL}"
            )
            files_to_delete.extend((f, rp, reason) for f, rp, reason in stale_files)

        if not files_to_delete:
            print(
                f"{Fore.GREEN}No orphaned, stale, or excluded files found in repository{Style.RESET_ALL}"
            )
            print(
                f"Scanned {sum(1 for _ in backup_dir.rglob('*') if _.is_file())} files in total"
            )
            return results

        if dry_run:
            for repo_file, relative_path, reason in files_to_delete:
                results["would_delete"].append(str(relative_path))
            print(
                f"{Fore.YELLOW}DRY RUN: Would delete {len(files_to_delete)} files{Style.RESET_ALL}"
            )
            return results

        # 実際の削除処理
        for repo_file, relative_path, reason in files_to_delete:
            try:
                repo_file.unlink()
                print(f"Deleted: {relative_path} ({reason})")
                results["deleted"].append(str(relative_path))
            except Exception as e:
                error_msg = f"Error deleting {relative_path}: {e}"
                print(f"  Error: {error_msg}")
                results["errors"].append(error_msg)

        # 空のディレクトリも削除
        self._cleanup_empty_directories(backup_dir)

        return results

    def _build_target_scopes(self) -> list[TargetScope]:
        """除外判定用のtarget情報を事前に構築（パフォーマンス最適化）"""
        scopes = []

        for target in self.config_manager.config.targets:
            expanded_path = self.config_manager.expand_path(target.path)
            direct_paths, glob_patterns = separate_direct_and_pattern_files(
                target.files or []
            )
            backup_subdir = target_backup_subdir(expanded_path)
            # collect_target_files() Phase 1と同じ正規化。バックアップが拒否する
            # direct pathは候補にしない
            normalized = [
                p.replace("\\", "/")
                for p in direct_paths
                if direct_path_violation(expanded_path, p) is None
            ]
            # direct pathはソース側で".."やシンボリックリンクがOSにより解決されるため、
            # プレフィックスからの逆算ではなく、正規化後のバックアップ先から逆引きする
            destinations: dict[Path, list[str]] = {}
            for p in normalized:
                destination = Path(backup_relative_destination(backup_subdir, p))
                destinations.setdefault(destination, []).append(p)
            scopes.append(
                TargetScope(
                    target=target,
                    expanded_path=expanded_path,
                    backup_prefix=Path(backup_subdir).parts,
                    direct_paths={Path(p): p for p in normalized},
                    direct_destinations=destinations,
                    direct_only=bool(direct_paths) and not glob_patterns,
                    unresolved=self.config_manager.should_skip_target(target),
                )
            )

        return scopes

    def _repo_file_candidates(
        self,
        repo_file: Path,
        relative_path: Path,
        target_scopes: list[TargetScope],
    ) -> list[tuple[TargetScope, Path]]:
        """リポジトリのファイルへバックアップしうるtargetと、対応するローカルパスを列挙

        バックアップ先の決定規則（target_backup_subdir）を逆にたどる。シンボリックリンクで
        同一実体を指すtargetや、同名ディレクトリへバックアップされるホーム外targetなど、
        複数のtargetが同じリポジトリパスに対応しうるため、該当するものをすべて返す。

        Args:
            repo_file: リポジトリ内のファイルパス
            relative_path: マシンディレクトリからの相対パス
            target_scopes: _build_target_scopes() で構築したtarget情報

        Returns:
            (scope, local_path) のリスト。暗号化ファイルは .enc を除いたパス。
            direct pathに対応する場合は、プレフィックスからの逆算ではなく
            Phase 1 がバックアップ時に読むパス（target / 設定上の表記、未正規化）。
            ローカルの存在確認は呼び出し側で行う。
        """
        candidates = []
        repo_parts = relative_path.parts
        is_encrypted = repo_file.suffix == ".enc"
        plain_relative = (
            relative_path.with_suffix("") if is_encrypted else relative_path
        )

        for scope in target_scopes:
            direct_paths = scope.direct_destinations.get(plain_relative)
            if direct_paths:
                candidates.extend(
                    (scope, scope.expanded_path / direct_path)
                    for direct_path in direct_paths
                )
                continue

            prefix = scope.backup_prefix
            if repo_parts[: len(prefix)] == prefix and len(repo_parts) > len(prefix):
                local_path = scope.expanded_path.joinpath(*repo_parts[len(prefix) :])
                if is_encrypted:
                    local_path = local_path.with_suffix("")
                candidates.append((scope, local_path))

        return candidates

    def _detect_config_exclusion(
        self,
        verdicts: list[tuple[TargetScope, Path, tuple[str, str | None] | None]],
    ) -> tuple[bool, str | None]:
        """リポジトリのファイルが現在の設定パターンでバックアップされなくなったかを判定

        ローカルに存在する候補が範囲内に1つ以上あり、そのすべてが設定パターンによって
        収集しない（blacklist / パターン不一致 / !除外）場合のみ除外とみなす。

        Args:
            verdicts: ローカルに存在する候補ごとの (scope, local_path, _evaluate_target_scope()の結果)

        Returns:
            (excluded, matched_pattern): 除外かどうかと、判定に使われたパターン（不明ならNone）
        """
        in_scope = False
        deciding_pattern = None

        for _scope, _path, verdict in verdicts:
            if verdict is None:
                continue

            decision, matched_pattern = verdict
            if decision not in (DECISION_BLACKLISTED, DECISION_EXCLUDED):
                return False, None

            in_scope = True
            if deciding_pattern is None:
                deciding_pattern = matched_pattern

        return in_scope, deciding_pattern

    def _evaluate_target_scope(
        self, scope: TargetScope, local_path: Path
    ) -> tuple[str, str | None] | None:
        """1つのtargetについて、ローカルファイルをバックアップ時と同じ規則で判定

        Returns:
            targetの範囲外ならNone。範囲内なら (decision, matched_pattern)。
            設定パターンで判断できない場合は DECISION_SKIPPED。
        """
        relative_path = local_path.relative_to(scope.expanded_path)

        target = scope.target

        # collect_target_files() Phase 1: direct pathはblacklistのみで判定
        direct_path = scope.direct_paths.get(relative_path)
        if direct_path is not None:
            # Phase 1と同じく設定上の表記のままアクセスする
            direct_file = scope.expanded_path / direct_path
            if not direct_file.is_file():
                return DECISION_SKIPPED, None
            blacklist_match = self._check_blacklist_match(
                direct_file, target, relative_path
            )
            if blacklist_match:
                return self._blacklist_verdict(
                    direct_file, blacklist_match, relative_path
                )
            # Phase 1と同じくfilesリスト全体の順序評価
            included, matched_pattern = evaluate_patterns_sequential(
                relative_path, target.files or []
            )
            if not included:
                return DECISION_EXCLUDED, matched_pattern
            return DECISION_INCLUDED, f"direct:{direct_path}"

        # direct pathのみのtargetは走査しない（collect_target_files()と同じ）
        if scope.direct_only:
            return None

        # 非再帰モードは直下のファイルのみが範囲
        if not target.recursive and len(relative_path.parts) != 1:
            return None

        decision, matched_pattern = self._classify_scanned_file(
            local_path, relative_path, target.files or [], target
        )
        if decision == DECISION_BLACKLISTED:
            return self._blacklist_verdict(local_path, matched_pattern, relative_path)

        return decision, matched_pattern

    def _blacklist_verdict(
        self,
        local_path: Path,
        matched_pattern: str | None,
        relative_path: Path | None = None,
    ) -> tuple[str, str | None]:
        """blacklist判定のうち、グローバルblacklist由来のものだけを除外として扱う

        should_exclude() は暗号化無効時の暗号化対象（encrypt_list / target.encrypt_files）も
        除外するが、これは暗号化設定に依存する一時的な状態のため削除理由にしない。
        """
        if self.config_manager.is_blacklisted(local_path, relative_path):
            return DECISION_BLACKLISTED, matched_pattern
        return DECISION_SKIPPED, None

    def _detect_stale_counterpart(
        self,
        repo_file: Path,
        backup_dir: Path,
        stale_checked: set,
        verdicts: list[tuple[TargetScope, Path, tuple[str, str | None] | None]],
    ) -> Optional[tuple]:
        """暗号化ステータス変更による stale counterpart を検知

        リポジトリに .env と .env.enc の両方が存在する場合、
        実際にこのファイルをバックアップするtarget（ローカルに存在し、収集対象と
        判定された候補）の should_encrypt_file() に基づいて不要な方を特定する。
        該当targetがない、または複数のtargetで判定が食い違う場合は両方を残す。

        Args:
            repo_file: リポジトリ内のファイルパス
            backup_dir: マシンのバックアップディレクトリ
            stale_checked: 処理済みペアの記録
            verdicts: ローカルに存在する候補ごとの (scope, local_path, 判定結果)

        Returns:
            (stale_file, stale_relative_path, reason) or None
        """
        # counterpartのパスを計算
        is_encrypted_file = repo_file.suffix == ".enc"
        if is_encrypted_file:
            counterpart = repo_file.parent / repo_file.name.removesuffix(".enc")
        else:
            counterpart = repo_file.parent / (repo_file.name + ".enc")

        # counterpartがリポジトリに存在しなければ重複なし
        if not counterpart.exists():
            return None

        # 正規化キーで重複チェック済みか確認（ペアを1回だけ処理）
        pair_key = tuple(sorted([str(repo_file), str(counterpart)]))
        if pair_key in stale_checked:
            return None
        stale_checked.add(pair_key)

        # バックアップ時と同じtargetの should_encrypt_file でどちらが正しいか判定
        decisions = {
            self.config_manager.should_encrypt_file(
                local_path,
                scope.target,
                local_path.relative_to(scope.expanded_path),
            )
            for scope, local_path, verdict in verdicts
            if verdict is not None and verdict[0] == DECISION_INCLUDED
        }
        if len(decisions) != 1:
            return None
        should_encrypt = decisions.pop()

        # stale側を特定（現在のファイルかcounterpartか、走査順に依存しない）
        if should_encrypt:
            # 暗号化すべき → 平文版がstale
            stale_file = counterpart if is_encrypted_file else repo_file
        else:
            # 平文でよい → 暗号化版がstale
            stale_file = repo_file if is_encrypted_file else counterpart

        stale_relative = stale_file.relative_to(backup_dir)
        stale_kind = "plaintext" if should_encrypt else "encrypted"
        correct_kind = "encrypted" if should_encrypt else "plaintext"
        print(
            f"  Stale: {stale_relative} (should be {correct_kind}, "
            f"stale {stale_kind} removed)"
        )
        return (stale_file, stale_relative, f"stale {stale_kind}")

    def _construct_local_path(self, relative_path: Path, backup_dir: Path) -> Path:
        """リポジトリの相対パスから対応するローカルパスを構築

        バックアップ時のロジックを逆算して、正確なローカルパスを復元する
        """
        home = Path.home()
        path_parts = relative_path.parts

        if not path_parts:
            return home

        # 設定からtargetを探して、バックアップ時のロジックを再現
        for target in self.config_manager.config.targets:
            expanded_path = self.config_manager.expand_path(target.path)

            # バックアップ時のbase_backup_dir決定ロジックを再現
            if str(expanded_path) == str(home):
                # ホームディレクトリ直下の場合
                # backup_dir直下にファイルが保存される
                return home / relative_path
            else:
                # ~/.ssh -> .ssh、ホーム外はディレクトリ名のみ
                backup_relative_path = target_backup_subdir(expanded_path)

                # relative_pathがこのbackup_relative_pathで始まるかチェック
                if str(relative_path).startswith(backup_relative_path):
                    # マッチした場合、元のtarget pathを復元
                    remaining_parts = relative_path.parts[
                        len(Path(backup_relative_path).parts) :
                    ]
                    if remaining_parts:
                        return expanded_path / Path(*remaining_parts)
                    else:
                        return expanded_path

        # どのtargetにもマッチしない場合、ホームディレクトリ直下と仮定
        # （ドットファイルなど）
        return home / relative_path

    def _cleanup_empty_directories(self, base_dir: Path):
        """空のディレクトリを削除"""
        try:
            # 深い階層から順に削除（ボトムアップ）
            for dir_path in sorted(
                base_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True
            ):
                if dir_path.is_dir() and not any(dir_path.iterdir()):
                    try:
                        dir_path.rmdir()
                        print(
                            f"Removed empty directory: {dir_path.relative_to(base_dir)}"
                        )
                    except OSError:
                        # ディレクトリが空でない場合はスキップ
                        pass
        except Exception as e:
            print(f"  Warning: Could not cleanup empty directories: {e}")

    def _build_target_mappings(self) -> Dict[str, Path]:
        """targetのマッピングを事前に構築（パフォーマンス最適化）"""
        mappings = {}
        home = Path.home()

        for target in self.config_manager.config.targets:
            expanded_path = self.config_manager.expand_path(target.path)

            if str(expanded_path) == str(home):
                # ホームディレクトリ直下の場合は特別なキー
                mappings["HOME_DIRECT"] = home
            else:
                # ~/.ssh -> .ssh、ホーム外はディレクトリ名のみ
                mappings[target_backup_subdir(expanded_path)] = expanded_path

        return mappings

    def _construct_local_path_fast(
        self, relative_path: Path, target_mappings: Dict[str, Path]
    ) -> Path:
        """高速化されたローカルパス構築"""
        home = Path.home()
        path_parts = relative_path.parts

        if not path_parts:
            return home

        first_part = path_parts[0]

        # 事前に構築されたマッピングから検索
        if first_part in target_mappings:
            target_path = target_mappings[first_part]
            remaining_parts = path_parts[1:] if len(path_parts) > 1 else []
            if remaining_parts:
                return target_path / Path(*remaining_parts)
            else:
                return target_path

        # ホームディレクトリ直下（ドットファイルなど）
        if "HOME_DIRECT" in target_mappings:
            return home / relative_path

        # フォールバック: ホームディレクトリ直下
        return home / relative_path
