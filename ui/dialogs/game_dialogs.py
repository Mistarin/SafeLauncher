import os
import getpass
from typing import Optional
from datetime import datetime
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QFormLayout,
    QFileDialog, QMessageBox, QComboBox, QProgressBar, QWidget, QFrame, QMenu,
    QStackedWidget, QPlainTextEdit, QGraphicsOpacityEffect, QApplication,
    QGridLayout, QScrollArea, QDateEdit, QSizePolicy
)
from PyQt6.QtCore import Qt, QSize, QPoint, QDate, QEvent, pyqtSignal, QVariantAnimation, QEasingCurve, QTimer, QUrl, QRegularExpression
from PyQt6.QtGui import QFont, QPixmap, QColor, QPainter, QIcon, QMovie, QDesktopServices, QPainterPath, QRegularExpressionValidator

from core.steamgriddb_client import SteamGridDBClient
from core.artwork_resource_service import ArtworkResourceService
from core.archive_extractor import executable_sort_key
from core.launch_diagnostics import persist_diagnostics
from core.date_formatting import qt_date_format
from ui.icons import get_app_icon, get_icon, get_app_icon_pixmap, get_icon_pixmap, icon_pixmap, LOGO_PATH, GIF_PATH, CONFIRM_GIF_PATH, draw_custom_lock_pixmap
from ui.threads import BannerFetcher, BannerDownloader, SafeLaunchLogReader
from ui.components.popup_shell import PopupDialog
from ui.components.check_field import CheckField as QCheckBox
from core.request_contracts import RequestPriority, ResourceStatus
from core.steam_ids import normalize_steam_app_id
from ui.resource_binding import ResourceBinding, bind_resource

from core.logger import get_logger

logger = get_logger("game_dialogs")

DEFAULT_SANDBOX_DIR = os.path.expanduser("~/Games/Sandbox")
UNSET_BUILD_DATE = QDate(1970, 1, 1)


class TodayFirstDateEdit(QDateEdit):
    """Date editor whose unset calendar opens on today's month."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCalendarPopup(True)
        self.calendarWidget().installEventFilter(self)
        self._show_calendar_at_today()

    def _show_calendar_at_today(self):
        if self.calendarWidget() is None:
            return
        today = QDate.currentDate()
        self.calendarWidget().setCurrentPage(today.year(), today.month())

    def setDate(self, date):
        super().setDate(date)
        if date == self.minimumDate():
            self._show_calendar_at_today()

    def eventFilter(self, watched, event):
        if watched is self.calendarWidget() and event.type() == QEvent.Type.Show:
            # Keep an actually stored date opening at that date.  Only the
            # special "Not set" value should jump away from the 1970 sentinel.
            if self.date() == self.minimumDate():
                self._show_calendar_at_today()
        return super().eventFilter(watched, event)


def ensure_sandbox_dir() -> str:
    """Guarantee ~/Games/Sandbox folder exists."""
    os.makedirs(DEFAULT_SANDBOX_DIR, mode=0o700, exist_ok=True)
    return DEFAULT_SANDBOX_DIR


def find_executables(dir_path: str) -> list[str]:
    """Find potential executable files in directory."""
    if not dir_path or not os.path.isdir(dir_path):
        return []
    
    exes = []
    for root, _, files in os.walk(dir_path):
        # Skip wine prefix directory to avoid listing wine exes
        if "prefix" in root.split(os.sep):
            continue
            
        for file in files:
            ext = os.path.splitext(file)[1].lower()
            if ext in ('.exe', '.bat', '.sh') or os.access(os.path.join(root, file), os.X_OK):
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, start=dir_path)
                exes.append(rel_path)
                
    # Prefer the actual game binary over installers and redistributables.
    exes.sort(key=executable_sort_key)
    return exes


def load_sandbox_config(dir_path: str) -> str | None:
    """Load executable relative path from .sandbox-config if present."""
    cfg_file = os.path.join(dir_path, ".sandbox-config")
    if os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("EXE="):
                        return line[4:].strip()
        except Exception:
            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
    return None


class AddGameDialog(PopupDialog):
    def __init__(self, parent=None, sgdb_client: SteamGridDBClient = None, request_manager=None):
        super().__init__("Add Game", parent)
        self.setMinimumSize(780, 560)
        self.resize(860, 680)
        self.setSizeGripEnabled(True)
        if os.path.exists(LOGO_PATH):
            self.setWindowIcon(QIcon(LOGO_PATH))
            
        self.sgdb_client = sgdb_client
        self.request_manager = request_manager
        self.artwork_resources = (
            ArtworkResourceService(request_manager, client=sgdb_client)
            if request_manager is not None and sgdb_client is not None
            else None
        )
        self.banner_path = None
        self._form_result = None
        self._version_result = None
        self._build_id_result = None
        self._build_date_result = None
        self._steam_id_result = None
        self.fetcher_thread = None
        self.downloader_thread = None
        self._banner_search_binding: ResourceBinding | None = None
        self._banner_download_binding: ResourceBinding | None = None
        self.extractor_thread = None
        self._close_requested = False
        self._pending_result = 0
        self.search_results = []
        self.selected_steam_id = ""
        
        ensure_sandbox_dir()

        # Root vertical layout (Title bar + Main body + Bottom action bar)
        root_layout = self._popup_root

        # Main Body Widget (2-Column Grid Layout)
        body_widget = QWidget()
        body_widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        body_widget.setStyleSheet("background: #121214;")
        body_layout = QHBoxLayout(body_widget)
        body_layout.setContentsMargins(20, 18, 20, 18)
        body_layout.setSpacing(16)

        # LEFT COLUMN: Game Configuration Form (~500px width)
        left_box = QVBoxLayout()
        left_box.setSpacing(14)

        sec_details = QLabel("Game Configuration")
        sec_details.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        sec_details.setStyleSheet(
            "color: #F4F4F5; background: transparent; border: none; "
            "padding: 0 0 8px 0; font-size: 14px; font-weight: 800;"
        )
        left_box.addWidget(sec_details)

        form_layout = QFormLayout()
        form_layout.setSpacing(12)
        form_layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)

        # Name
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g., Portal 2, Cyberpunk 2077")
        self.name_input.setMinimumHeight(36)
        form_layout.addRow("Game Name:", self.name_input)

        self.steam_id_input = QLineEdit()
        self.steam_id_input.setPlaceholderText("Optional Steam AppID, e.g. 1321440")
        self.steam_id_input.setValidator(
            QRegularExpressionValidator(QRegularExpression(r"^(|[1-9][0-9]{0,9})$"), self.steam_id_input)
        )
        self.steam_id_input.setMinimumHeight(36)
        form_layout.addRow("Steam AppID:", self.steam_id_input)

        # Game Path
        self.path_input = QLineEdit()
        self.path_input.setPlaceholderText(f"e.g., {DEFAULT_SANDBOX_DIR}/MyGame")
        self.path_input.setMinimumHeight(36)
        
        browse_folder_btn = QPushButton(" Browse...")
        browse_folder_btn.setIcon(get_app_icon("sandbox"))
        browse_folder_btn.setMinimumHeight(36)
        browse_folder_btn.clicked.connect(self._browse_path)

        path_row = QHBoxLayout()
        path_row.addWidget(self.path_input)
        path_row.addWidget(browse_folder_btn)
        form_layout.addRow("Game Directory:", path_row)

        # Executable
        self.exe_combo = QComboBox()
        self.exe_combo.setEditable(True)
        self._exe_user_edited = False
        self.exe_combo.setPlaceholderText("e.g., game.exe, bin/game.exe, start.sh")
        self.exe_combo.setMinimumHeight(36)
        # An editable combo keeps the previously selected item's userData
        # after the user types a different executable.  Clear the selection
        # on manual edits so get_values() cannot silently save the stale path.
        self.exe_combo.lineEdit().textEdited.connect(
            self._on_executable_edited
        )
        
        exe_browse_btn = QPushButton(" Browse...")
        exe_browse_btn.setIcon(get_app_icon("sandbox"))
        exe_browse_btn.setMinimumHeight(36)
        exe_browse_btn.clicked.connect(self._browse_exe)
        
        exe_row = QHBoxLayout()
        exe_row.addWidget(self.exe_combo)
        exe_row.addWidget(exe_browse_btn)
        form_layout.addRow("Executable File:", exe_row)

        # Launch Mode
        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumHeight(36)
        # UMU currently launches with full host networking (see
        # FirejailSandboxRunner).  Keep the legacy ``umu_net`` value readable
        # when editing old records, but do not present two identical choices
        # to users creating a new game.
        self.mode_combo.addItem(get_app_icon("shield"), "UMU – Standard (networked)", "umu")
        self.mode_combo.addItem(get_app_icon("wine"), "Wine – Legacy (offline)", "wine")
        self.mode_combo.addItem(get_app_icon("terminal"), "Native Linux", "linux")
        form_layout.addRow("Runner Mode:", self.mode_combo)

        self.version_input = QLineEdit()
        self.version_input.setPlaceholderText("e.g., V 0.33.7.2")
        self.version_input.setMinimumHeight(36)
        form_layout.addRow("Current Version:", self.version_input)

        self.build_id_input = QLineEdit()
        self.build_id_input.setPlaceholderText("Optional Steam build ID, e.g. 14258963")
        self.build_id_input.setMinimumHeight(36)
        form_layout.addRow("Installed Steam Build ID:", self.build_id_input)

        self.build_date_input = TodayFirstDateEdit()
        self.build_date_input.setCalendarPopup(True)
        self.build_date_input.setDisplayFormat(qt_date_format(getattr(parent, "date_format", "")))
        self.build_date_input.setDateRange(UNSET_BUILD_DATE, QDate(9999, 12, 31))
        self.build_date_input.setSpecialValueText("Not set")
        self.build_date_input.setDate(UNSET_BUILD_DATE)
        self.build_date_input.setMinimumHeight(36)
        form_layout.addRow("Installed Build Date:", self.build_date_input)

        self.patch_notes_input = QLineEdit()
        self.patch_notes_input.setPlaceholderText("https://...")
        self.patch_notes_input.setMinimumHeight(36)
        form_layout.addRow("Patch Notes URL:", self.patch_notes_input)

        self.polish_property_form(form_layout)

        left_box.addLayout(form_layout)

        # Status Label / Banner
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            "color: #4ADE80; background: transparent; border: none; "
            "font-weight: bold; font-size: 11px; padding: 0px;"
        )
        left_box.addWidget(self.status_label)

        self.install_progress = QProgressBar()
        self.install_progress.setRange(0, 0)
        self.install_progress.setFixedHeight(6)
        self.install_progress.setVisible(False)
        left_box.addWidget(self.install_progress)
        self.cancel_install_btn = QPushButton("Cancel extraction")
        self.cancel_install_btn.setVisible(False)
        self.cancel_install_btn.clicked.connect(self._cancel_extraction)
        left_box.addWidget(self.cancel_install_btn)

        self.left_box = left_box
        left_box.addStretch()

        left_panel = QFrame()
        left_panel.setObjectName("editGameFormPanel")
        left_panel.setStyleSheet(
            "QFrame#editGameFormPanel { background: #18181B; border: none; border-radius: 12px; }"
        )
        left_panel_layout = QVBoxLayout(left_panel)
        left_panel_layout.setContentsMargins(20, 18, 20, 18)
        left_panel_layout.addLayout(left_box)
        body_layout.addWidget(left_panel, stretch=3)

        # RIGHT COLUMN: Cover Art & Steam Grid DB Search (~280px width)
        right_box = QVBoxLayout()
        right_box.setSpacing(12)
        right_box.setAlignment(Qt.AlignmentFlag.AlignTop)

        sec_cover = QLabel("Cover Art")
        sec_cover.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        sec_cover.setStyleSheet(
            "color: #F4F4F5; background: transparent; border: none; "
            "padding: 0 0 8px 0; font-size: 14px; font-weight: 800;"
        )
        right_box.addWidget(sec_cover)

        # Banner preview card (2:3 portrait aspect ratio)
        preview_container = QHBoxLayout()
        self.banner_label = QLabel()
        self.banner_label.setFixedSize(QSize(180, 270))
        self.banner_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner_label.setStyleSheet("border: none; background: transparent;")
        self.banner_label.setPixmap(self._render_preview_card(None))
        preview_container.addWidget(self.banner_label, 0, Qt.AlignmentFlag.AlignCenter)
        right_box.addLayout(preview_container)

        # Search cover art button
        self.fetch_btn = QPushButton(" Search Cover Art")
        self.fetch_btn.setIcon(get_app_icon("search"))
        self.fetch_btn.setMinimumHeight(34)
        self.fetch_btn.clicked.connect(self._fetch_banner)
        right_box.addWidget(self.fetch_btn)

        skip_btn = QPushButton(" Clear Cover Art")
        skip_btn.setIcon(get_icon("ph.x-circle-bold"))
        skip_btn.setMinimumHeight(32)
        skip_btn.clicked.connect(self._skip_banner)
        right_box.addWidget(skip_btn)

        right_panel = QFrame()
        right_panel.setObjectName("editGameArtPanel")
        right_panel.setStyleSheet(
            "QFrame#editGameArtPanel { background: #18181B; border: none; border-radius: 12px; }"
        )
        right_panel_layout = QVBoxLayout(right_panel)
        right_panel_layout.setContentsMargins(20, 18, 20, 18)
        right_panel_layout.addLayout(right_box)
        body_layout.addWidget(right_panel, stretch=2)
        root_layout.addWidget(body_widget)

        # BOTTOM ACTION TOOLBAR
        bottom_frame = QFrame()
        bottom_frame.setObjectName("editGameActionPanel")
        bottom_frame.setStyleSheet(
            "QFrame#editGameActionPanel { background: #18181B; "
            "border: none; border-radius: 12px; }"
        )
        bottom_layout = QHBoxLayout(bottom_frame)
        bottom_layout.setContentsMargins(20, 18, 20, 18)
        self.bottom_layout = bottom_layout

        bottom_layout.addStretch()

        cancel_btn = QPushButton(" Cancel")
        cancel_btn.setIcon(get_app_icon("close"))
        cancel_btn.setMinimumSize(110, 38)
        cancel_btn.clicked.connect(self.reject)
        bottom_layout.addWidget(cancel_btn)

        self.add_btn = QPushButton(" Add Game")
        self.add_btn.setIcon(get_app_icon("add"))
        self.add_btn.setMinimumSize(140, 38)
        self.add_btn.setStyleSheet("QPushButton { background: #2e7d32; color: white; font-weight: bold; border-radius: 6px; } QPushButton:hover { background: #388e3c; }")
        self.add_btn.clicked.connect(self._accept_form)
        bottom_layout.addWidget(self.add_btn)

        # Give the action panel the same outer spacing as the two content
        # panels so all three surfaces read as one coherent composition.
        bottom_shell = QWidget()
        bottom_shell.setStyleSheet("background: transparent;")
        bottom_shell_layout = QHBoxLayout(bottom_shell)
        bottom_shell_layout.setContentsMargins(20, 0, 20, 18)
        bottom_shell_layout.addWidget(bottom_frame)
        root_layout.addWidget(bottom_shell)
        self.setStyleSheet("""
            QDialog { background: #121214; border: none; border-radius: 8px; }
            QLabel { color: #F4F4F5; font-size: 12px; }
            QLineEdit { background: #18181B; color: #F4F4F5; border: none; padding: 6px 10px; border-radius: 6px; }
            QLineEdit:focus { border: none; background: #202024; }
            QPushButton { background: #18181B; color: #F4F4F5; border: none; padding: 6px 14px; border-radius: 6px; font-weight: 600; }
            QPushButton:hover { background: #202024; }
            QComboBox { background: #18181B; color: #F4F4F5; border: none; padding: 6px 10px; border-radius: 6px; }
            QComboBox::drop-down { border: none; }
            QListWidget { background: #18181B; color: #F4F4F5; border: none; border-radius: 8px; }
            QListWidget::item { padding: 6px; }
            QListWidget::item:selected { background: #202024; color: #55ACED; }
            QListWidget::item:hover { background: #202024; }
        """)

    def closeEvent(self, event):
        """Defer dialog destruction until banner/archive workers have stopped."""
        self._close_managed_artwork_bindings()
        if self._defer_thread_close(0):
            event.ignore()
            return
        super().closeEvent(event)

    def done(self, result: int) -> None:
        """Protect modal accept/reject paths as well as the window close path."""
        self._close_managed_artwork_bindings()
        if self._defer_thread_close(result):
            return
        super().done(result)

    def _close_managed_artwork_bindings(self) -> None:
        for binding_name in ("_banner_search_binding", "_banner_download_binding"):
            binding = getattr(self, binding_name, None)
            if binding is not None:
                binding.close()
                binding.deleteLater()
                setattr(self, binding_name, None)

    def _defer_thread_close(self, result: int) -> bool:
        active = [
            thread for thread in (
                self.fetcher_thread,
                self.downloader_thread,
                self.extractor_thread,
            )
            if thread is not None and thread.isRunning()
        ]
        if not active:
            return False

        self._close_requested = True
        self._pending_result = result
        for thread in active:
            try:
                thread.requestInterruption()
            except RuntimeError:
                continue
            try:
                thread.finished.disconnect(self._finish_deferred_thread_close)
            except (TypeError, RuntimeError):
                pass
            try:
                thread.finished.connect(self._finish_deferred_thread_close)
            except RuntimeError:
                pass
        self.hide()
        if not any(thread.isRunning() for thread in active):
            QTimer.singleShot(0, self._finish_deferred_thread_close)
        return True

    def _finish_deferred_thread_close(self) -> None:
        if not self._close_requested:
            return
        if any(
            thread is not None and thread.isRunning()
            for thread in (
                self.fetcher_thread,
                self.downloader_thread,
                self.extractor_thread,
            )
        ):
            return
        result = self._pending_result
        self._close_requested = False
        self._pending_result = 0
        super().done(result)
    
    def _scan_and_populate_exes(self, path: str):
        """Scan directory for executables and populate dropdown"""
        exes = find_executables(path)
        self.exe_combo.clear()
        
        cfg_exe = load_sandbox_config(path)
        if cfg_exe:
            if cfg_exe not in exes:
                exes.insert(0, cfg_exe)
            else:
                exes.remove(cfg_exe)
                exes.insert(0, cfg_exe)
                
        if exes:
            from core.archive_installer import ArchiveInstaller
            candidates = {candidate.relative_path: candidate for candidate in ArchiveInstaller().candidates(path)}
            for relative in exes:
                candidate = candidates.get(relative)
                from core.disk_utils import format_size
                size = format_size(candidate.size_bytes) if candidate else "unknown size"
                kind = candidate.kind if candidate else "Executable"
                icon = get_icon("ph.terminal-window-bold") if relative.lower().endswith(".sh") else get_app_icon("wine")
                self.exe_combo.addItem(icon, f"{relative}  ·  {kind}  ·  {size}", relative)
            self.exe_combo.setCurrentIndex(0)
    
    def _browse_path(self):
        """Browse for an existing game directory"""
        path = QFileDialog.getExistingDirectory(
            self,
            "Select Game Directory",
            DEFAULT_SANDBOX_DIR
        )
        if path:
            self.path_input.setText(path)
            folder_name = os.path.basename(path.rstrip("/\\"))
            if not self.name_input.text().strip() and folder_name:
                self.name_input.setText(folder_name)
            self._scan_and_populate_exes(path)
    
    def _browse_exe(self):
        """Browse for executable file relative to game path if possible"""
        game_path = self.path_input.text().strip() or DEFAULT_SANDBOX_DIR
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Executable",
            game_path,
            "Executables (*.exe *.bat *.sh);;All Files (*)"
        )
        if path:
            inside_game = False
            if game_path:
                try:
                    game_real = os.path.realpath(game_path)
                    exe_real = os.path.realpath(path)
                    inside_game = os.path.commonpath([game_real, exe_real]) == game_real
                except ValueError:
                    inside_game = False
            if inside_game:
                rel = os.path.relpath(path, start=game_path)
                self._exe_user_edited = True
                self.exe_combo.setCurrentIndex(-1)
                self.exe_combo.setEditText(rel)
            else:
                filename = os.path.basename(path)
                self._exe_user_edited = True
                self.exe_combo.setCurrentIndex(-1)
                self.exe_combo.setEditText(filename)

    def _on_executable_edited(self, _text: str):
        self._exe_user_edited = True
        self.exe_combo.setCurrentIndex(-1)
    
    def _fetch_banner(self):
        game_name = self.name_input.text().strip()
        if not game_name:
            QMessageBox.warning(self, "Error", "Please enter a game name first.")
            return
        
        if not self.sgdb_client:
            QMessageBox.warning(self, "Error", "Banner fetcher not available.")
            return
        
        self.fetch_btn.setEnabled(False)
        self.fetch_btn.setText("Searching...")

        if self.request_manager is not None:
            if self._banner_search_binding is not None:
                self._banner_search_binding.close()
                self._banner_search_binding.deleteLater()
            service = self.artwork_resources
            if service is None:
                self._on_search_error("Artwork resource service is unavailable")
                self._reset_fetch_button()
                return
            handle = service.request_search(
                game_name,
                priority=RequestPriority.NORMAL,
            )
            key = handle.key
            self._banner_search_binding = bind_resource(
                self.request_manager,
                key,
                lambda result: self._on_managed_banner_search_state(result),
                self,
                cancel_on_close=True,
            )
            return
        
        self.fetcher_thread = BannerFetcher(game_name, self.sgdb_client, parent=self, request_manager=self.request_manager)
        self.fetcher_thread.results_found.connect(self._on_results_found)
        self.fetcher_thread.error_occurred.connect(self._on_search_error)
        self.fetcher_thread.finished.connect(self._reset_fetch_button)
        fetcher = self.fetcher_thread
        fetcher.finished.connect(lambda thread=fetcher: self._release_fetcher(thread))
        fetcher.finished.connect(fetcher.deleteLater)
        self.fetcher_thread.start()

    def _on_managed_banner_search_state(self, result) -> None:
        if result.status in {ResourceStatus.READY, ResourceStatus.STALE}:
            value = result.value if isinstance(result.value, dict) else {}
            if value.get("found") and value.get("results"):
                self._on_results_found(value["results"])
            else:
                self._on_search_error("No games found matching your search")
            self._reset_fetch_button()
        elif result.status in {
            ResourceStatus.ERROR,
            ResourceStatus.OFFLINE,
            ResourceStatus.UNAVAILABLE,
            ResourceStatus.AUTHENTICATION_REQUIRED,
            ResourceStatus.PERMISSION_DENIED,
            ResourceStatus.CONFLICT,
            ResourceStatus.CANCELLED,
        }:
            if result.status != ResourceStatus.CANCELLED:
                self._on_search_error(str(result.error or result.status.value))
            self._reset_fetch_button()

    def _release_fetcher(self, thread) -> None:
        """Release a completed artwork lookup before the next search."""
        if self.fetcher_thread is thread:
            self.fetcher_thread = None
    
    def _on_results_found(self, results: list):
        """Display search results in a floating overlay popup menu right below the search button"""
        self.search_results = results
        if not results:
            if hasattr(self.parent(), '_show_toast'):
                self.parent()._show_toast("No cover art found on Steam.", is_error=True)
            return

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #181818;
                color: #ffffff;
                border: 1px solid #333333;
                border-radius: 6px;
                padding: 6px;
            }
            QMenu::item {
                padding: 8px 16px;
                border-radius: 4px;
                font-weight: bold;
                font-size: 12px;
            }
            QMenu::item:selected {
                background-color: #202024;
                color: #64b5f6;
            }
        """)

        for i, result in enumerate(results):
            name = result.get('name', 'Unknown')
            released = result.get('released', 'Unknown')
            action = menu.addAction(get_app_icon("library"), f"{name} ({released})")
            action.setData(i)

        pos = self.fetch_btn.mapToGlobal(QPoint(0, self.fetch_btn.height()))
        selected_action = menu.exec(pos)
        if selected_action is not None:
            idx = selected_action.data()
            if idx is not None and 0 <= idx < len(self.search_results):
                self._select_result_idx(idx)

    def _select_result_idx(self, idx: int):
        """Download and set selected result from popup menu"""
        if 0 <= idx < len(self.search_results):
            result = self.search_results[idx]
            self.selected_steam_id = str(result.get('appid') or "").strip()
            self.steam_id_input.setText(self.selected_steam_id)
            banner_url = result.get('banner_url')
            if banner_url and self.sgdb_client:
                if self.request_manager is not None:
                    if self._banner_download_binding is not None:
                        self._banner_download_binding.close()
                        self._banner_download_binding.deleteLater()
                    service = self.artwork_resources
                    if service is None:
                        self._on_search_error("Artwork resource service is unavailable")
                        return
                    handle = service.request_banner(
                        str(banner_url),
                        priority=RequestPriority.CRITICAL,
                    )
                    key = handle.key
                    self._banner_download_binding = bind_resource(
                        self.request_manager,
                        key,
                        lambda state: self._on_managed_banner_download_state(state),
                        self,
                        cancel_on_close=True,
                    )
                    return
                if self.downloader_thread and self.downloader_thread.isRunning():
                    self.downloader_thread.requestInterruption()
                    if not self.downloader_thread.wait(3000):
                        self._on_search_error("The previous cover download is still stopping; please try again.")
                        return
                self.downloader_thread = BannerDownloader(banner_url, self.sgdb_client, parent=self, request_manager=self.request_manager)
                downloader = self.downloader_thread
                downloader.download_complete.connect(self._on_banner_downloaded)
                downloader.finished.connect(lambda thread=downloader: self._release_downloader(thread))
                downloader.finished.connect(downloader.deleteLater)
                downloader.start()

    def _on_managed_banner_download_state(self, result) -> None:
        if result.status in {ResourceStatus.READY, ResourceStatus.STALE}:
            self._on_banner_downloaded(str(result.value or ""))
        elif result.status in {
            ResourceStatus.ERROR,
            ResourceStatus.OFFLINE,
            ResourceStatus.UNAVAILABLE,
            ResourceStatus.AUTHENTICATION_REQUIRED,
            ResourceStatus.PERMISSION_DENIED,
            ResourceStatus.CONFLICT,
        }:
            self._on_search_error(str(result.error or "Banner download failed."))

    def _release_downloader(self, thread) -> None:
        """Release a completed artwork download before another selection."""
        if self.downloader_thread is thread:
            self.downloader_thread = None
    
    def _render_preview_card(self, pixmap_source: Optional[QPixmap] = None) -> QPixmap:
        """Render a polished 180x270 preview card with 10px rounded corners, or fallback icon."""
        target_size = QSize(180, 270)
        res = QPixmap(target_size)
        res.fill(Qt.GlobalColor.transparent)
        p = QPainter(res)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        
        path = QPainterPath()
        path.addRoundedRect(0, 0, target_size.width(), target_size.height(), 10, 10)
        
        if pixmap_source and not pixmap_source.isNull():
            scaled = pixmap_source.scaled(
                target_size,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation
            )
            crop_x = max(0, (scaled.width() - target_size.width()) // 2)
            crop_y = max(0, (scaled.height() - target_size.height()) // 2)
            cropped = scaled.copy(crop_x, crop_y, target_size.width(), target_size.height())
            
            p.setClipPath(path)
            p.drawPixmap(0, 0, cropped)
            p.setClipping(False)
            p.setPen(QColor(255, 255, 255, 30))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(0, 0, target_size.width(), target_size.height(), 10, 10)
        else:
            p.setBrush(QColor("#18181B"))
            p.setPen(QColor(255, 255, 255, 20))
            p.drawRoundedRect(0, 0, target_size.width(), target_size.height(), 10, 10)
            
            ico = get_icon_pixmap("ph.image-bold", 48, color="#4A5568")
            p.drawPixmap((target_size.width() - 48) // 2, (target_size.height() // 2) - 36, ico)
            
            p.setPen(QColor("#71717A"))
            p.setFont(QFont("Arial", 11, QFont.Weight.Medium))
            text_rect = res.rect().adjusted(10, (target_size.height() // 2) + 18, -10, -10)
            p.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, "No Cover Art")
            
        p.end()
        return res

    def _on_banner_downloaded(self, image_path: str):
        """Update preview image when background download completes with smooth scaling"""
        if image_path and os.path.exists(image_path):
            self.banner_path = image_path
            pixmap = QPixmap(image_path)
            if not pixmap.isNull():
                self.banner_label.setPixmap(self._render_preview_card(pixmap))
    
    def _on_search_error(self, error_msg: str):
        """Handle search error"""
        QMessageBox.information(self, "Search Info", error_msg)

    def _reset_fetch_button(self):
        """Re-enable fetch button"""
        self.fetch_btn.setEnabled(True)
        self.fetch_btn.setText("Search for Cover Art (Steam Store)")
    
    def _skip_banner(self):
        """Clear cover art preview and mark as explicitly cleared."""
        self.banner_path = "none"
        self.banner_label.setPixmap(self._render_preview_card(None))

    def _cancel_extraction(self):
        if self.extractor_thread and self.extractor_thread.isRunning():
            self.extractor_thread.requestInterruption()
            self.status_label.setText("Cancelling extraction…")
    
    def _read_form_values(self):
        """Read form widgets while they are guaranteed to still exist."""
        mode = self.mode_combo.currentData()
        if mode not in ("umu", "umu_net", "wine", "linux"):
            mode = {
                "UMU – Standard (networked)": "umu",
                "Wine – Legacy (offline)": "wine",
                "Native Linux": "linux",
            }.get(self.mode_combo.currentText().strip(), "umu")
        if self.exe_combo.currentIndex() >= 0 and self.exe_combo.currentData():
            executable = str(self.exe_combo.currentData()).strip()
        else:
            executable = self.exe_combo.currentText().strip()

        # Strip any UI formatting like " · Windows executable · 906.3 MB"
        if " · " in executable:
            executable = executable.split(" · ")[0].strip()
        if "  ·  " in executable:
            executable = executable.split("  ·  ")[0].strip()

        return (
            self.name_input.text().strip(),
            self.path_input.text().strip(),
            (executable or "").strip(),
            mode,
            self.banner_path
        )

    def _accept_form(self):
        """Validate and snapshot form values before closing the dialog."""
        if not self._validate_form():
            return
        self._form_result = self._read_form_values()
        self._steam_id_result = normalize_steam_app_id(self.steam_id_input.text())
        self._version_result = (
            self.version_input.text().strip(),
            self.patch_notes_input.text().strip(),
        )
        if hasattr(self, "build_id_input"):
            self._build_id_result = self.build_id_input.text().strip()
        if hasattr(self, "build_date_input"):
            self._build_date_result = self.get_build_date()
        self.accept()

    def _set_form_error(self, message: str, widget: QWidget | None = None) -> None:
        """Keep invalid forms open and explain the correction inline."""
        self.status_label.setStyleSheet(
            "color: #F05D6C; background: transparent; border: none; "
            "font-weight: bold; font-size: 11px; padding: 0px;"
        )
        self.status_label.setText(message)
        if widget is not None:
            widget.setStyleSheet("border: 1px solid #F05D6C;")
            widget.setFocus()

    def _validate_form(self) -> bool:
        name = self.name_input.text().strip()
        raw_path = self.path_input.text().strip()
        path = os.path.abspath(os.path.expanduser(raw_path)) if raw_path else ""
        executable = self.exe_combo.currentData() or self.exe_combo.currentText().strip()
        executable = str(executable or "").split(" · ", 1)[0].strip()

        if not name:
            self._set_form_error("Enter a game name.", self.name_input)
            return False
        if not path or not os.path.isdir(path):
            self._set_form_error("Choose an existing game directory.", self.path_input)
            return False
        if not executable:
            self._set_form_error("Choose or enter the game's executable file.", self.exe_combo)
            return False

        for field in (self.name_input, self.path_input, self.exe_combo):
            field.setStyleSheet("")
        self.status_label.setText("")
        self.status_label.setStyleSheet(
            "color: #4ADE80; background: transparent; border: none; "
            "font-weight: bold; font-size: 11px; padding: 0px;"
        )
        return True

    def get_values(self):
        """Return the accepted form snapshot, or current values before exec()."""
        if self._form_result is not None:
            return self._form_result
        return self._read_form_values()

    def get_steam_id(self) -> str:
        """Return the manually entered or automatically selected Steam AppID."""
        value = self._steam_id_result if self._steam_id_result is not None else self.steam_id_input.text()
        return normalize_steam_app_id(value)

    def get_version_metadata(self) -> tuple[str, str]:
        if self._version_result is not None:
            return self._version_result
        return self.version_input.text().strip(), self.patch_notes_input.text().strip()

    def get_build_id(self) -> str:
        """Return the optional installed Steam build reference."""
        if self._build_id_result is not None:
            return self._build_id_result
        return self.build_id_input.text().strip()

    def get_build_date(self) -> int:
        """Return the manually entered installed-build date as a timestamp."""
        if self._build_date_result is not None:
            return self._build_date_result
        selected = self.build_date_input.date()
        if selected == UNSET_BUILD_DATE:
            return 0
        try:
            return int(datetime(selected.year(), selected.month(), selected.day()).timestamp())
        except (OverflowError, OSError, ValueError):
            return 0


class EditGameDialog(AddGameDialog):
    """Dialog pre-populated with existing game details allowing editing name, path, exe, mode, and cover art."""
    mark_current_requested = pyqtSignal(int)
    LIFECYCLE_RESULT = 2

    def __init__(self, game_data: tuple, parent=None, sgdb_client: SteamGridDBClient = None, request_manager=None):
        resolved_rm = request_manager if request_manager is not None else getattr(parent, "request_manager", None)
        super().__init__(parent, sgdb_client, request_manager=resolved_rm)
        self.setWindowTitle("Edit Game Settings")
        self.title_bar.title_label.setText("Edit Game Settings")
        
        game_id, name, path, exe, mode, banner_url, steam_id, *_ = (*game_data, 0)
        self.game_id = game_id
        self.game_name = str(name or "Game")
        self.is_archived = bool(game_data[17]) if len(game_data) > 17 and game_data[17] else False
        self.lifecycle_action = ""
        self.banner_path = banner_url
        
        self.name_input.setText(name or "")
        self.steam_id_input.setText(str(steam_id or ""))
        if len(game_data) > 15:
            self.version_input.setText(game_data[15] or "")
        if len(game_data) > 16:
            self.patch_notes_input.setText(game_data[16] or "")
        self.path_input.setText(path or "")
        
        if path and os.path.exists(path):
            self._scan_and_populate_exes(path)
            
        # The database value is the user's current setting.  The sidecar file
        # is only a compatibility export; using it here could resurrect an
        # older auto-detected installer and overwrite a newer database value.
        effective_exe = exe
        if effective_exe:
            # Select the existing item by its userData when possible.  Using
            # setEditText() alone leaves currentData() pointing at the first
            # auto-detected executable (often Redist/DXWebSetup.exe).
            exe_idx = self.exe_combo.findData(effective_exe)
            if exe_idx >= 0:
                self.exe_combo.setCurrentIndex(exe_idx)
            else:
                self.exe_combo.setCurrentIndex(-1)
                self.exe_combo.setEditText(effective_exe)
            
        mode_idx = self.mode_combo.findData(mode)
        if mode_idx < 0:
            if mode == "umu_net":
                self.mode_combo.addItem(
                    get_app_icon("shield"),
                    "UMU – Standard (legacy compatibility)",
                    "umu_net",
                )
                mode_idx = self.mode_combo.findData(mode)
        if mode_idx < 0:
            mode_idx = self.mode_combo.findText(mode)
        if mode_idx >= 0:
            self.mode_combo.setCurrentIndex(mode_idx)
            
        if banner_url and os.path.exists(banner_url):
            self._on_banner_downloaded(banner_url)
            
        self.add_btn.setText("Save Changes")
        self.add_btn.setIcon(get_app_icon("export"))

        self.btn_lifecycle = QPushButton("Uninstall / Delete…")
        self.btn_lifecycle.setIcon(get_icon("ph.trash-bold", color="#F05D6C"))
        self.btn_lifecycle.setIconSize(QSize(15, 15))
        self.btn_lifecycle.setMinimumSize(150, 38)
        self.btn_lifecycle.setToolTip(
            "Uninstall the game while keeping its record, or permanently delete it."
        )
        self.btn_lifecycle.setStyleSheet("""
            QPushButton {
                background: transparent;
                color: #F05D6C;
                border: 1px solid rgba(240, 93, 108, 0.35);
                border-radius: 6px;
                padding: 0 12px;
                font-weight: 600;
            }
            QPushButton:hover {
                background: rgba(240, 93, 108, 0.12);
                border-color: #F05D6C;
                color: #FFFFFF;
            }
        """)
        self.btn_lifecycle.clicked.connect(self._choose_lifecycle_action)
        # The base dialog owns the bottom toolbar. Put lifecycle management
        # on the left, separated from Cancel and Save on the right.
        self.bottom_layout.insertWidget(0, self.btn_lifecycle)

        update_note = QLabel("Steam update tracking only records a build as installed.\nIt does not download or update game files.")
        update_note.setWordWrap(True)
        update_note.setStyleSheet("color: #A1A1AA; font-size: 10px; padding-top: 8px; background: transparent;")
        self.left_box.insertWidget(self.left_box.count() - 1, update_note)

        self.mark_current_btn = QPushButton("Mark Steam Build as Current")
        self.mark_current_btn.setToolTip("Use only after updating the game manually through Steam or by replacing its files.")
        self.mark_current_btn.clicked.connect(self._on_mark_current_clicked)
        self.left_box.insertWidget(self.left_box.count() - 1, self.mark_current_btn)

        # Keep the persisted build ID visible when editing an existing game.
        if len(game_data) > 11:
            self.build_id_input.setText(str(game_data[11] or ""))
        if len(game_data) > 20 and game_data[20]:
            build_date = int(game_data[20])
        else:
            build_date = 0
        if build_date > 0:
            try:
                stored_date = datetime.fromtimestamp(build_date)
                self.build_date_input.setDate(
                    QDate(stored_date.year, stored_date.month, stored_date.day)
                )
            except (OSError, ValueError, OverflowError):
                pass

        self.build_reference_was_edited = False
        self.build_id_input.textEdited.connect(self._on_build_reference_edited)
        self.build_date_input.dateChanged.connect(self._on_build_reference_edited)

    def _on_build_reference_edited(self, *_args):
        self.build_reference_was_edited = True

    def _on_mark_current_clicked(self):
        parent_win = self.parent()
        latest = getattr(parent_win, 'latest_checked_build_id', "") if parent_win else ""
        latest_date = getattr(parent_win, 'latest_checked_build_date', 0) if parent_win else 0
        if latest and hasattr(self, 'build_id_input'):
            self.build_id_input.setText(str(latest))
            self.build_reference_was_edited = True
        if latest_date and hasattr(self, 'build_date_input'):
            try:
                stored_date = datetime.fromtimestamp(int(latest_date))
                self.build_date_input.setDate(
                    QDate(stored_date.year, stored_date.month, stored_date.day)
                )
            except (OSError, ValueError, OverflowError):
                pass
        self.mark_current_requested.emit(self.game_id)

    def _choose_lifecycle_action(self) -> None:
        chooser = CustomRemoveDialog(
            self.game_name,
            self,
            is_archived=self.is_archived,
        )
        if chooser.exec() != QDialog.DialogCode.Accepted or not chooser.choice:
            return
        self.lifecycle_action = str(chooser.choice)
        # A distinct result prevents MainWindow from treating this as a form
        # save and, importantly, avoids reading any Qt form fields after the
        # edit dialog has closed.
        self.done(self.LIFECYCLE_RESULT)

    def get_build_id(self) -> str:
        """Get the manually entered or recorded Steam build ID."""
        if self._build_id_result is not None:
            return self._build_id_result
        return self.build_id_input.text().strip() if hasattr(self, 'build_id_input') else ""


class LaunchOptionsDialog(PopupDialog):
    """Custom styled dark modal dialog for selecting game launch runner modes."""
    def __init__(self, game_data: tuple, parent=None):
        super().__init__(f"Launch Options - {game_data[1]}", parent)
        mode = (*game_data, 0)[4]
        self.game_data = game_data
        self.selected_mode = None
        self.is_default = False

        self.setFixedWidth(480)
        root_layout = self._popup_root

        # Body container
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(22, 20, 22, 22)
        body_layout.setSpacing(12)

        info_label = QLabel("Select runner mode to launch:")
        info_label.setStyleSheet("color: #aaaaaa; font-size: 12px; font-weight: bold;")
        body_layout.addWidget(info_label)

        btn_umu = self._create_option_button(
            "UMU – Standard (networked)",
            "Recommended Windows path via Proton. Note: currently has full host network access.",
            "shield"
        )
        btn_umu.clicked.connect(lambda: self._select("umu"))
        body_layout.addWidget(btn_umu)

        btn_wine = self._create_option_button(
            "Wine – Legacy (offline)",
            "Runs directly with system Wine without the Proton wrapper. Sandboxed without network access.",
            "wine"
        )
        btn_wine.clicked.connect(lambda: self._select("wine"))
        body_layout.addWidget(btn_wine)

        if mode == "linux":
            btn_linux = self._create_option_button(
                "Native Linux",
                "Runs directly as a native Linux executable in Firejail",
                "terminal"
            )
            btn_linux.clicked.connect(lambda: self._select("linux"))
            body_layout.addWidget(btn_linux)

        self.set_as_default_cb = QCheckBox("Remember as default launch mode for this game")
        self.set_as_default_cb.setChecked(True)
        self.set_as_default_cb.setStyleSheet("""
            QCheckBox {
                color: #cccccc;
                font-size: 11px;
                font-weight: bold;
                padding-top: 5px;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 1px solid #444;
                background: #181818;
            }
            QCheckBox::indicator:checked {
                background: #52565e;
                border-color: #737780;
            }
        """)
        body_layout.addWidget(self.set_as_default_cb)

        root_layout.addWidget(body)
        self.setStyleSheet("""
            QDialog {
                background-color: #121212;
                border: 1px solid #2a2a2a;
                border-radius: 8px;
            }
        """)

    def _create_option_button(self, title: str, subtitle: str, icon_key: str) -> QPushButton:
        btn = QPushButton()
        btn.setIcon(get_app_icon(icon_key))
        btn.setIconSize(QSize(22, 22))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumHeight(56)
        btn.setStyleSheet("""
            QPushButton {
                background: #1c1c1c;
                color: #ffffff;
                border: 1px solid #333333;
                border-radius: 6px;
                padding: 10px 16px;
                text-align: left;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background: #202024;
                border-color: #737780;
                color: #ffffff;
            }
        """)
        btn.setText(f"{title}\n{subtitle}")
        return btn

    def _select(self, mode: str):
        self.selected_mode = mode
        try:
            self.is_default = self.set_as_default_cb.isChecked()
        except RuntimeError:
            pass
        self.accept()


class SafeLaunchDialog(PopupDialog):
    """Sleek, non-blocking animated dark card diagnostic popup for game launches."""
    retry_requested = pyqtSignal(str)
    performance_retry_requested = pyqtSignal()
    unsafe_launch_requested = pyqtSignal()
    edit_game_requested = pyqtSignal()
    prefix_maintenance_requested = pyqtSignal()
    settings_requested = pyqtSignal()
    runtime_manager_requested = pyqtSignal()

    def __init__(self, game_name: str, user_name: str = None, process=None, parent=None, session_manager=None, game_id: int = None):
        super().__init__(f"Safe Launch Log - {game_name}", parent)
        self.game_name = game_name
        self.user_name = user_name or getpass.getuser().capitalize()
        self.process = process
        self.session_manager = session_manager
        self.game_id = game_id
        self.diagnostics = getattr(process, "safelauncher_diagnostics", None)
        if self.diagnostics:
            self.diagnostics.game_name = game_name
        self.log_lines = []
        self.launch_finished = False
        self._diagnostics_persisted = False
        self._diagnostics_path = ""
        self.handoff_shown = False
        self.requires_proton_setup = False
        import time
        self.startup_started_at = time.monotonic()
        self.startup_grace_seconds = 15.0

        self.setMinimumSize(620, 440)
        self.resize(760, 600)
        self.setSizeGripEnabled(True)

        if parent:
            p_geo = parent.geometry()
            self.move(
                p_geo.x() + (p_geo.width() - self.width()) // 2,
                p_geo.y() + (p_geo.height() - self.height()) // 2
            )

        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

        root_layout = self.popup_layout(margins=(20, 20, 20, 20), spacing=10)

        self.setStyleSheet("""
            QDialog {
                background-color: #121214;
                border: 2px solid #27272a;
                border-radius: 16px;
            }
        """)

        self.stack = QStackedWidget()
        root_layout.addWidget(self.stack)

        self.close_log_button = QPushButton("Close")
        self.close_log_button.setObjectName("launchCloseButton")
        self.close_log_button.setFixedHeight(34)
        self.close_log_button.clicked.connect(self.reject)
        root_footer = QHBoxLayout()
        root_footer.setContentsMargins(0, 0, 0, 0)
        root_footer.addStretch(1)
        root_footer.addWidget(self.close_log_button)
        root_footer.addStretch(1)
        root_layout.addLayout(root_footer)

        # PAGE 0: Pudgy Penguin GIF Intro Stage
        self.page_gif = QWidget()
        gif_layout = QVBoxLayout(self.page_gif)
        gif_layout.setContentsMargins(0, 0, 0, 0)
        gif_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        gif_layout.addStretch(1)

        self.gif_label = QLabel()
        self.gif_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if os.path.exists(GIF_PATH):
            self.movie = QMovie(GIF_PATH)
            self.movie.setScaledSize(QSize(120, 120))
            self.gif_label.setMovie(self.movie)
            self.movie.start()
        else:
            self.gif_label.setPixmap(draw_custom_lock_pixmap(80, is_ready=False))

        gif_layout.addWidget(self.gif_label, 0, Qt.AlignmentFlag.AlignCenter)

        gif_title = QLabel("Securing Game Launch...")
        gif_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        gif_title.setStyleSheet("color: #ffffff; font-size: 18px; font-weight: bold; margin-top: 10px;")
        gif_layout.addWidget(gif_title, 0, Qt.AlignmentFlag.AlignCenter)

        gif_sub = QLabel(f"Preparing isolated Firejail container for '{game_name}'")
        gif_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        gif_sub.setStyleSheet("color: #a1a1aa; font-size: 12px; margin-top: 4px;")
        gif_layout.addWidget(gif_sub, 0, Qt.AlignmentFlag.AlignCenter)

        gif_layout.addStretch(1)
        self.stack.addWidget(self.page_gif)

        # PAGE 1: Virtual Environment Console Stage
        self.page_console = QWidget()
        self.page_console.setObjectName("launchConsolePage")
        console_layout = QVBoxLayout(self.page_console)
        console_layout.setContentsMargins(8, 4, 8, 8)
        console_layout.setSpacing(9)

        self.header_title = QLabel("Preparing Virtual Environment...")
        self.header_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.header_title.setStyleSheet("color: #ffffff; font-size: 17px; font-weight: bold;")
        console_layout.addWidget(self.header_title)

        self.header_sub = QLabel(f"Initializing Firejail & UMU sandbox for '{game_name}'")
        self.header_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.header_sub.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        console_layout.addWidget(self.header_sub)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(5)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background: #1c1c22;
                border: none;
                border-radius: 2.5px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #15803d, stop:1 #22c55e);
                border-radius: 2.5px;
            }
        """)
        console_layout.addWidget(self.progress_bar)

        self.console = QPlainTextEdit()
        self.console.setObjectName("launchConsole")
        self.console.setReadOnly(True)
        self.console.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.console.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.console.document().setMaximumBlockCount(4000)
        console_layout.addWidget(self.console)
        self.stack.addWidget(self.page_console)

        # PAGE 3: Launch failure screen
        self.page_error = QWidget()
        self.page_error.setObjectName("launchErrorPage")
        error_layout = QVBoxLayout(self.page_error)
        error_layout.setContentsMargins(20, 16, 20, 12)
        error_layout.setSpacing(10)

        self.error_title = QLabel("Game launch failed")
        self.error_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_title.setStyleSheet("color: #fca5a5; font-size: 19px; font-weight: bold;")
        error_layout.addWidget(self.error_title)

        self.error_summary = QLabel()
        self.error_summary.setWordWrap(True)
        self.error_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_summary.setStyleSheet("color: #d4d4d8; font-size: 12px;")
        error_layout.addWidget(self.error_summary)

        self.error_details = QPlainTextEdit()
        self.error_details.setObjectName("launchErrorDetails")
        self.error_details.setReadOnly(True)
        self.error_details.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.error_details.setMinimumHeight(190)
        self.error_details.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.error_details.document().setMaximumBlockCount(4000)
        error_layout.addWidget(self.error_details)

        diagnostics_buttons = QHBoxLayout()
        diagnostics_buttons.setContentsMargins(0, 0, 0, 0)
        diagnostics_buttons.setSpacing(8)
        diagnostics_buttons.addStretch(1)
        copy_diagnostics = QPushButton("Copy diagnostics")
        copy_diagnostics.setObjectName("launchUtilityButton")
        copy_diagnostics.setFixedHeight(34)
        copy_diagnostics.setMinimumWidth(150)
        copy_diagnostics.clicked.connect(self._copy_diagnostics)
        diagnostics_buttons.addWidget(copy_diagnostics)
        open_logs = QPushButton("Open log folder")
        open_logs.setObjectName("launchUtilityButton")
        open_logs.setFixedHeight(34)
        open_logs.setMinimumWidth(150)
        open_logs.clicked.connect(self._open_log_folder)
        diagnostics_buttons.addWidget(open_logs)
        diagnostics_buttons.addStretch(1)
        error_layout.addLayout(diagnostics_buttons)

        recovery_panel = QFrame()
        recovery_panel.setObjectName("launchActionPanel")
        recovery_buttons = QGridLayout(recovery_panel)
        recovery_buttons.setContentsMargins(12, 12, 12, 12)
        recovery_buttons.setHorizontalSpacing(8)
        recovery_buttons.setVerticalSpacing(8)
        recovery_buttons.setColumnStretch(0, 1)
        recovery_buttons.setColumnStretch(1, 1)
        self._recovery_layout = recovery_buttons
        self._recovery_panel = recovery_panel
        self.recovery_actions = {}
        retry_safe = QPushButton("Retry safe")
        retry_safe.setObjectName("launchRecoveryButton")
        retry_safe.setFixedHeight(36)
        retry_safe.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        retry_safe.setToolTip("Retry using the sandboxed Wine fallback.")
        retry_safe.clicked.connect(lambda: self._request_retry("wine"))
        self.recovery_actions["safe_retry"] = retry_safe
        recovery_buttons.addWidget(retry_safe, 0, 0)
        retry_performance = QPushButton("Retry without performance overrides")
        retry_performance.setObjectName("launchRecoveryButton")
        retry_performance.setFixedHeight(36)
        retry_performance.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        retry_performance.clicked.connect(self._request_performance_retry)
        self.recovery_actions["performance_retry"] = retry_performance
        recovery_buttons.addWidget(retry_performance, 0, 1)
        edit_game = QPushButton("Edit executable")
        edit_game.setObjectName("launchRecoveryButton")
        edit_game.setFixedHeight(36)
        edit_game.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        edit_game.clicked.connect(self._request_edit_game)
        self.recovery_actions["edit_game"] = edit_game
        recovery_buttons.addWidget(edit_game, 1, 0)
        prefix = QPushButton("Prefix maintenance")
        prefix.setObjectName("launchRecoveryButton")
        prefix.setFixedHeight(36)
        prefix.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        prefix.clicked.connect(self._request_prefix_maintenance)
        self.recovery_actions["prefix"] = prefix
        recovery_buttons.addWidget(prefix, 1, 1)
        runtime = QPushButton("Runtime manager")
        runtime.setObjectName("launchRecoveryButton")
        runtime.setFixedHeight(36)
        runtime.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        runtime.clicked.connect(self._request_runtime_manager)
        self.recovery_actions["runtime"] = runtime
        recovery_buttons.addWidget(runtime, 2, 0)
        settings = QPushButton("Open settings")
        settings.setObjectName("launchRecoveryButton")
        settings.setFixedHeight(36)
        settings.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        settings.clicked.connect(self._request_settings)
        self.recovery_actions["settings"] = settings
        recovery_buttons.addWidget(settings, 2, 1)
        unsafe = QPushButton("Launch without sandbox (UNSAFE)")
        unsafe.setObjectName("launchDangerButton")
        unsafe.setFixedHeight(36)
        unsafe.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        unsafe.clicked.connect(self._request_unsafe_launch)
        self.recovery_actions["unsafe"] = unsafe
        recovery_buttons.addWidget(unsafe, 3, 0, 1, 2)
        self._recovery_action_order = (
            "safe_retry", "performance_retry", "edit_game", "prefix",
            "runtime", "settings", "unsafe",
        )
        self._reflow_recovery_actions()
        error_layout.addWidget(recovery_panel)

        self.stack.addWidget(self.page_error)

        # PAGE 2: Confirmation Greeting Screen
        self.page_confirm = QWidget()
        confirm_layout = QVBoxLayout(self.page_confirm)
        confirm_layout.setContentsMargins(0, 0, 0, 0)
        confirm_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        confirm_layout.addStretch(1)

        self.confirm_label = QLabel()
        self.confirm_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if os.path.exists(CONFIRM_GIF_PATH):
            self.confirm_movie = QMovie(CONFIRM_GIF_PATH)
            self.confirm_movie.setScaledSize(QSize(100, 100))
            self.confirm_label.setMovie(self.confirm_movie)
            self.confirm_movie.start()
        else:
            self.confirm_label.setPixmap(draw_custom_lock_pixmap(80, is_ready=True))

        confirm_layout.addWidget(self.confirm_label, 0, Qt.AlignmentFlag.AlignCenter)

        self.confirm_title = QLabel(f"Enjoy your time, {self.user_name}!")
        self.confirm_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.confirm_title.setStyleSheet("color: #ffffff; font-size: 22px; font-weight: bold; margin-top: 12px;")
        confirm_layout.addWidget(self.confirm_title, 0, Qt.AlignmentFlag.AlignCenter)

        self.confirm_sub = QLabel(f"'{game_name}' is running safely in Firejail sandbox")
        self.confirm_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.confirm_sub.setStyleSheet("color: #a1a1aa; font-size: 13px; margin-top: 6px;")
        confirm_layout.addWidget(self.confirm_sub, 0, Qt.AlignmentFlag.AlignCenter)

        confirm_layout.addStretch(1)
        self.stack.addWidget(self.page_confirm)

        self.dialog_opacity = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.dialog_opacity)
        self.dialog_opacity.setOpacity(1.0)

        import time, shutil
        t_str = time.strftime("%H:%M:%S")
        if shutil.which("firejail"):
            self.append_log(f"[{t_str}] [SECURITY] Initializing Firejail namespace isolation...")
            self.append_log(f"[{t_str}] [SECURITY] Applying filesystem whitelist & Firejail isolation...")
        else:
            self.append_log(f"[{t_str}] [WARNING] Firejail is not installed on this system.")
            self.append_log(f"[{t_str}] [FALLBACK] Running game in direct unsandboxed execution mode.")
        self.append_log(f"[{t_str}] [RUNNER] Loading Proton / Wine runtime container...")
        self.append_log(f"[{t_str}] [EXEC] Launching process for '{game_name}'...")
        if self.session_manager is not None and self.game_id is not None and self.diagnostics:
            self.session_manager.attach_diagnostics(self.game_id, self.diagnostics)

        self.process_log_path = getattr(self.process, "safelauncher_log_path", None)
        self._process_log_offset = 0
        self._extra_log_offsets = {}
        if self.process_log_path:
            self.log_poll_timer = QTimer(self)
            self.log_poll_timer.setInterval(250)
            self.log_poll_timer.timeout.connect(self._poll_process_log)
            self.log_poll_timer.start()
        elif self.process and getattr(self.process, 'stdout', None):
            self.reader_thread = SafeLaunchLogReader(self.process, self)
            self.reader_thread.log_line.connect(self.append_log)
            self.reader_thread.finished.connect(self.reader_thread.deleteLater)
            self.reader_thread.start()

        self.process_timer = None
        if self.session_manager is not None and self.game_id is not None:
            self.session_manager.session_finished.connect(self._on_managed_session_finished)
            self.session_manager.session_failed.connect(self._on_managed_session_finished)
        else:
            # Compatibility path for dialogs created outside MainWindow.
            self.process_timer = QTimer(self)
            self.process_timer.setInterval(200)
            self.process_timer.timeout.connect(self._check_process_state)
            self.process_timer.start()

        self.stack.setCurrentIndex(0)

        self.gif_timer = QTimer(self)
        self.gif_timer.setSingleShot(True)
        self.gif_timer.timeout.connect(self._goto_console_stage)
        self.gif_timer.start(2200)

    def _goto_console_stage(self):
        self.stack.setCurrentIndex(1)
        self.progress_anim = QVariantAnimation(self)
        self.progress_anim.setStartValue(0)
        self.progress_anim.setEndValue(100)
        self.progress_anim.setDuration(3500)
        self.progress_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.progress_anim.valueChanged.connect(self.progress_bar.setValue)
        self.progress_anim.finished.connect(self._goto_confirmation_stage)
        self.progress_anim.start()

    def _format_log_html(self, text: str) -> str:
        """Format log line with syntax coloring based on message severity/type."""
        import html
        escaped = html.escape(text)
        lower = text.lower()

        import getpass
        current_user_prefix = f"{getpass.getuser()} "
        # If line is part of process tree / ps output, keep neutral unless explicit log tag
        is_process_line = any(text.strip().startswith(prefix) for prefix in (
            current_user_prefix, "root ", "\\_", "|", "systemd+", "dbus ", "avahi ", "rtkit ", "polkitd "
        )) or "/proc/self" in lower

        if is_process_line and not any(tag in lower for tag in ("[error]", "[warning]", "[security]", "[success]")):
            color = "#f4f4f5"
            weight = "normal"
            return f"<span style='color: {color}; font-weight: {weight}; font-family: monospace;'>{escaped}</span>"

        # 1. Red: Real Errors, Crashes, Failures
        has_error = (
            any(token in lower for token in (
                "[error]", "error:", " err ", "failed", "failure", "traceback",
                "exception", "segfault", "permission denied", "cannot open",
                "no such file"
            )) or (
                "crash" in lower and "--enable-crash-reporter" not in lower and "crashhelper" not in lower and "crashreporter" not in lower
            )
        )

        if has_error:
            color = "#f87171"
            weight = "bold"
        # 2. Green: Success, Ready, Clean status
        elif any(token in lower for token in (
            "[success]", "[status]", "[exit]", "[ready]", "[ok]",
            "[reason]", "up and running", "up to date", "all checks successful",
            "initialized cleanly", "finished cleanly"
        )):
            color = "#4ade80"
            weight = "bold"
        # 3. Orange / Amber: Warnings, Security steps, Fallbacks, Fixes, Probes
        elif any(token in lower for token in (
            "[warning]", "[warn]", "warn:", "warning", "[fallback]",
            "[security]", "[runner]", "[exec]", "[proton log]",
            "protonfixes", "throttled", "[diagnostics]", "timeout",
            "skipped", "ignoring"
        )):
            color = "#fb923c"
            weight = "normal"
        # 4. White / Light Zinc: Neutral logs, Process outputs, Versions
        else:
            color = "#f4f4f5"
            weight = "normal"

        return f"<span style='color: {color}; font-weight: {weight}; font-family: monospace;'>{escaped}</span>"

    def append_log(self, text: str):
        if text:
            self.log_lines.append(text)
            if self.diagnostics:
                self.diagnostics.output.append(text)
            
            html_line = self._format_log_html(text)
            self.console.appendHtml(html_line)
            if hasattr(self, "error_details") and self.stack.currentWidget() is self.page_error:
                self.error_details.appendHtml(html_line)
            sb = self.console.verticalScrollBar()
            if sb:
                sb.setValue(sb.maximum())

            if "parent is shutting down" in text.lower() and not self.handoff_shown:
                QTimer.singleShot(350, self._check_process_state)

            # Detect UMU runtime download or extraction in progress
            lower_text = text.lower()
            if ("downloading umu-proton" in lower_text or "downloading proton" in lower_text or
                ("downloading" in lower_text and any(ext in lower_text for ext in (".tar.gz", ".sha512", ".tar.xz", "runtime"))) or
                "umu is downloading" in lower_text):
                self.requires_proton_setup = True
                self._is_downloading_runtime = True
                if hasattr(self, "gif_timer") and self.gif_timer.isActive():
                    self.gif_timer.stop()
                    self._goto_console_stage()
                if hasattr(self, "progress_anim") and self.progress_anim.state() == QVariantAnimation.State.Running:
                    self.progress_anim.stop()
                self.header_title.setText("Downloading Proton Runtime...")
                self.header_sub.setText("UMU is downloading the Proton compatibility layer (one-time setup). Please wait...")
                self.progress_bar.setRange(0, 0)  # Indeterminate pulse animation

            elif "extracting" in lower_text and ("proton" in lower_text or "umu" in lower_text or "tar" in lower_text or "runtime" in lower_text):
                self._is_downloading_runtime = True
                if hasattr(self, "gif_timer") and self.gif_timer.isActive():
                    self.gif_timer.stop()
                    self._goto_console_stage()
                if hasattr(self, "progress_anim") and self.progress_anim.state() == QVariantAnimation.State.Running:
                    self.progress_anim.stop()
                self.header_title.setText("Extracting Proton Runtime...")
                self.header_sub.setText("Configuring Proton compatibility files in Steam compatibility directory...")
                self.progress_bar.setRange(0, 0)

            elif getattr(self, "_is_downloading_runtime", False):
                if any(k in lower_text for k in (
                    "fsync: up and running", "esync: up and running", "wine: created prefix",
                    "setting up wine prefix", "wine: configuration in", "proton: ", "wine server:"
                )):
                    self._is_downloading_runtime = False
                    self.progress_bar.setRange(0, 100)
                    self.progress_bar.setValue(100)
                    self._goto_confirmation_stage()

    def _poll_process_log(self):
        path = getattr(self, "process_log_path", None)
        paths = []
        if path:
            paths.append((path, ""))
        for extra_path in getattr(self.process, "safelauncher_extra_log_paths", []):
            paths.append((extra_path, f"[PROTON LOG] {extra_path}"))

        for log_path, marker in paths:
            if not os.path.exists(log_path):
                continue
            try:
                if marker and log_path not in self._extra_log_offsets:
                    self._extra_log_offsets[log_path] = 0
                    self.append_log(marker)
                offset = self._process_log_offset if not marker else self._extra_log_offsets[log_path]
                with open(log_path, "r", encoding="utf-8", errors="replace") as stream:
                    stream.seek(offset)
                    new_text = stream.read()
                    new_offset = stream.tell()
                if marker:
                    self._extra_log_offsets[log_path] = new_offset
                else:
                    self._process_log_offset = new_offset
                if new_text:
                    lines = new_text.splitlines()
                    live_limit = 250
                    if len(lines) > live_limit:
                        omitted = len(lines) - live_limit
                        omitted_lines = lines[:omitted]
                        self.log_lines.extend(omitted_lines)
                        if self.diagnostics:
                            self.diagnostics.output.extend(omitted_lines)
                        self.append_log(
                            f"[diagnostics] {omitted} lines kept in the file log; "
                            "live display was throttled to keep the window responsive."
                        )
                        lines = lines[-live_limit:]
                    for line in lines:
                        self.append_log(line)
            except OSError:
                continue

    def _goto_confirmation_stage(self):
        if self.launch_finished:
            return
        if getattr(self, "_is_downloading_runtime", False):
            # Defer confirmation while Proton runtime is downloading/extracting
            return
        if self.process and self.process.poll() is not None:
            self._check_process_state()
            return
        self.handoff_shown = True
        if self.diagnostics:
            self.diagnostics.session_observed = True
            if self.session_manager is not None and self.game_id is not None:
                self.session_manager.mark_observed(self.game_id)
        import time
        t_str = time.strftime("%H:%M:%S")
        self.append_log(f"[{t_str}] [SUCCESS] Sandbox container initialized cleanly.")
        self.append_log(f"[{t_str}] [STATUS] Handing off control to {self.game_name}. Have fun!")

        # Start hardware recording if addon is active in auto mode
        try:
            from core.plugins.gpu_screen_recorder import GpuRecorderService
            rec_svc = GpuRecorderService.instance()
            if rec_svc.config.enabled and rec_svc.config.mode in ("auto_game", "replay_buffer"):
                rec_svc.start_recording(self.game_name, is_replay=(rec_svc.config.mode == "replay_buffer"))
        except Exception:
            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)

        self.header_title.setText("Game running: launch log")
        self.header_sub.setText(f"'{self.game_name}' is running in the sandbox container")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.stack.setCurrentWidget(self.page_console)

    def _check_process_state(self):
        if not self.process or self.launch_finished:
            return

        return_code = self.process.poll()
        if return_code is None:
            return

        self.launch_finished = True
        if self.process_timer is not None:
            self.process_timer.stop()
        if hasattr(self, "progress_anim"):
            self.progress_anim.stop()
        if hasattr(self, "gif_timer"):
            self.gif_timer.stop()

        try:
            from core.plugins.gpu_screen_recorder import GpuRecorderService
            rec_svc = GpuRecorderService.instance()
            if rec_svc.config.enabled and rec_svc.is_running():
                rec_svc.stop_recording()
        except Exception:
            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)

        if getattr(self, "process_log_path", None):
            self._poll_process_log()
        details = "\n".join(self.log_lines)
        lower_details = details.lower()

        # If process exited cleanly with code 0 and was already running / handed off
        has_game_run_markers = any(marker in lower_details for marker in (
            "presenter:", "actual swap chain", "engaging frame rate limiter",
            "setting display mode", "fsync: up and running", "dxvk:", "vulkan:"
        ))
        if return_code == 0 and (self.handoff_shown or has_game_run_markers):
            import time
            t_str = time.strftime("%H:%M:%S")
            self.append_log(f"[{t_str}] [EXIT] '{self.game_name}' finished cleanly (exit code 0).")
            self.header_title.setText("Game session finished")
            self.header_sub.setText(f"'{self.game_name}' exited cleanly (exit code 0)")
            self.progress_bar.setValue(100)
            self.stack.setCurrentWidget(self.page_console)
            if self.diagnostics:
                self.diagnostics.return_code = return_code
                self.diagnostics.output = list(self.log_lines)
                self.diagnostics.session_observed = True
                self._persist_session_diagnostics()
            return

        if return_code < 0:
            reason = f"The launcher was terminated by signal {-return_code}."
        elif return_code == 0:
            reason = "Proton/UMU exited before the game reached the running state."
        else:
            reason = f"Proton/UMU exited with code {return_code}."

        steam_api_failure = any(token in lower_details for token in (
            "steam_api64.dll", "steam_api.dll", "steamapi_", "steam api",
            "steamapps_v", "steamapps", "unimplemented function steam",
        ))
        if self.diagnostics:
            self.diagnostics.return_code = return_code
            self.diagnostics.output = list(self.log_lines)
            self.diagnostics.session_observed = bool(self.handoff_shown or has_game_run_markers)
            self._persist_session_diagnostics()
            reason = self.diagnostics.actionable_explanation()
        self.requires_proton_setup = any(marker in lower_details for marker in (
            "proton not found",
            "protonpath is not set",
            "error: protonpath",
            "umu has not been setup",
            "steamrt4 validation failed",
            "could not find steamrt4",
            "an internet connection is required to setup umu",
        ))
        if steam_api_failure:
            # Keep the Steam/API disclaimer as the primary explanation even
            # when Wine also emitted generic library or exit-code warnings.
            reason = self.diagnostics.actionable_explanation() if self.diagnostics else (
                "Disclaimer: the sandbox initialized, but the game requires a Steam API/client unavailable in this launch mode."
            )
        elif "libcrypto.so" in lower_details or "openssl_" in lower_details:
            reason += " A packaged launcher library was loaded by a host runtime tool. Restart using the updated SafeLauncher build."
        elif "no such file" in lower_details or "cannot open" in lower_details:
            reason += " Check that the selected executable path is correct."
        elif "no permissions to create a new namespace" in lower_details or "unprivileged_userns_clone" in lower_details:
            reason += " The kernel has disabled unprivileged user namespaces; enable kernel.unprivileged_userns_clone=1 or use a compatible kernel/container configuration."
        elif ("proton" in lower_details or "umu" in lower_details) and not any(token in lower_details for token in ("steam_api64.dll", "steam_api.dll", "steamapi_", "steam api")):
            reason += " Check the Proton/UMU runtime and the game prefix."

        # Keep the actionable conclusion as the final readable console line.
        # This is deliberately a green SafeLauncher message, distinct from
        # the red/orange runtime output above it.
        self.append_log(f"[REASON] {reason}")
        if self.diagnostics:
            self.diagnostics.return_code = return_code
            self.diagnostics.output = list(self.log_lines)
            self._persist_session_diagnostics()
        self.error_summary.setText(reason)
        self.error_details.setPlainText(self.diagnostics.as_text() if self.diagnostics else (details or "No diagnostic output was produced."))
        self._configure_recovery_actions()
        self.stack.setCurrentWidget(self.page_error)

    def _on_managed_session_finished(self, session):
        """Render the manager's terminal result without polling the process."""
        if self.game_id is None or session.game_id != self.game_id or self.launch_finished:
            return
        self._check_process_state()

    def _persist_session_diagnostics(self):
        """Persist through the owning game session exactly once."""
        if not self.diagnostics:
            return ""
        if self._diagnostics_persisted:
            return self._diagnostics_path
        if self.session_manager is not None and self.game_id is not None:
            path = self.session_manager.finalize_diagnostics(self.game_id, self.diagnostics)
        else:
            path = persist_diagnostics(self.diagnostics)
        self._diagnostics_path = path or ""
        self._diagnostics_persisted = True
        return self._diagnostics_path

    def _reflow_recovery_actions(self) -> None:
        """Pack only available recovery actions into a stable two-column grid.

        Hiding a widget in a pre-populated QGridLayout leaves its original
        column/row semantics behind.  That made Prefix maintenance appear to
        jump down or sit on its own row when an earlier recommendation was
        unavailable.  Rebuilding the small layout keeps the visible actions
        contiguous and centered at every failure category.
        """
        layout = getattr(self, "_recovery_layout", None)
        if layout is None:
            return

        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setVisible(False)

        visible = [
            name for name in getattr(self, "_recovery_action_order", ())
            if bool(self.recovery_actions[name].property("_recovery_visible"))
        ]
        row = 0
        column = 0
        for name in visible:
            button = self.recovery_actions[name]
            button.setVisible(True)
            if name == "unsafe":
                if column:
                    row += 1
                layout.addWidget(button, row, 0, 1, 2)
                row += 1
                column = 0
                continue
            layout.addWidget(button, row, column)
            if column == 0:
                column = 1
            else:
                row += 1
                column = 0
        if column:
            row += 1
        layout.setRowStretch(row, 1)

    def _configure_recovery_actions(self):
        actions = set(self.diagnostics.recommended_actions()) if self.diagnostics else {"safe_retry", "copy", "logs"}
        for name, button in self.recovery_actions.items():
            button.setProperty("_recovery_visible", name in actions)
        self._reflow_recovery_actions()
        self._recovery_panel.setVisible(any(
            bool(button.property("_recovery_visible"))
            for button in self.recovery_actions.values()
        ))
        self.error_title.setText(
            f"Game launch failed · {(self.diagnostics.failure_category if self.diagnostics else 'unknown').replace('_', ' ').title()}"
        )

    def _copy_diagnostics(self):
        text = self.diagnostics.as_text() if self.diagnostics else self.error_details.toPlainText()
        QApplication.clipboard().setText(text)

    def _open_log_folder(self):
        path = getattr(self.diagnostics, "log_path", "") if self.diagnostics else ""
        folder = os.path.dirname(path) if path else os.path.expanduser("~/.local/state/safelauncher/diagnostics")
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _request_retry(self, mode: str):
        self.retry_requested.emit(mode)
        self.accept()

    def _request_unsafe_launch(self):
        self.unsafe_launch_requested.emit()
        self.accept()

    def _request_performance_retry(self):
        self.performance_retry_requested.emit()
        self.accept()

    def _request_edit_game(self):
        self.edit_game_requested.emit()
        self.accept()

    def _request_prefix_maintenance(self):
        self.prefix_maintenance_requested.emit()
        self.accept()

    def _request_settings(self):
        self.settings_requested.emit()
        self.accept()

    def _request_runtime_manager(self):
        self.runtime_manager_requested.emit()
        self.accept()

    def _fade_out_dialog(self):
        if self.process and self.process.poll() is not None and not self.launch_finished:
            self._check_process_state()
            if self.stack.currentWidget() is self.page_error:
                return
        fade_dialog = QVariantAnimation(self)
        fade_dialog.setStartValue(1.0)
        fade_dialog.setEndValue(0.0)
        fade_dialog.setDuration(500)
        fade_dialog.setEasingCurve(QEasingCurve.Type.OutCubic)
        fade_dialog.valueChanged.connect(self.dialog_opacity.setOpacity)
        fade_dialog.finished.connect(self.accept)
        fade_dialog.start()
        self._fade_dialog = fade_dialog

    def _cleanup_resources(self):
        for timer_name in ("gif_timer", "process_timer", "close_timer"):
            timer = getattr(self, timer_name, None)
            if timer:
                timer.stop()
        log_poll_timer = getattr(self, "log_poll_timer", None)
        if log_poll_timer:
            log_poll_timer.stop()
        progress_anim = getattr(self, "progress_anim", None)
        if progress_anim:
            progress_anim.stop()
        fade_anim = getattr(self, "_fade_dialog", None)
        if fade_anim:
            fade_anim.stop()
        reader = getattr(self, "reader_thread", None)
        if reader and reader.isRunning():
            reader.stop()
        if self.session_manager is not None and self.game_id is not None:
            try:
                self.session_manager.release(self.game_id)
            except RuntimeError:
                pass

    def accept(self):
        self._cleanup_resources()
        super().accept()

    def reject(self):
        self._cleanup_resources()
        super().reject()

    def closeEvent(self, event):
        self._cleanup_resources()
        super().closeEvent(event)


def detect_linux_distro() -> tuple[str, str]:
    """Detect Linux distribution and return (os_name, install_command)."""
    os_name = "Linux"
    cmd = "sudo apt install firejail"
    if os.path.exists('/etc/os-release'):
        try:
            info = {}
            with open('/etc/os-release') as f:
                for line in f:
                    if '=' in line:
                        k, v = line.strip().split('=', 1)
                        info[k] = v.strip('\"\'')
            id_str = info.get('ID', '').lower()
            like_str = info.get('ID_LIKE', '').lower()
            name_str = info.get('NAME', 'Linux')

            if 'arch' in id_str or 'arch' in like_str or 'manjaro' in id_str or 'endeavour' in id_str or 'cachy' in id_str:
                return (name_str, 'sudo pacman -S firejail umu-launcher')
            elif 'fedora' in id_str or 'fedora' in like_str or 'rhel' in id_str:
                return (name_str, 'sudo dnf install firejail')
            elif 'suse' in id_str or 'suse' in like_str:
                return (name_str, 'sudo zypper install firejail')
            elif 'ubuntu' in id_str or 'debian' in id_str or 'mint' in id_str or 'pop' in id_str:
                return (name_str, 'sudo apt update && sudo apt install firejail')
            return (name_str, cmd)
        except Exception:
            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
    return (os_name, cmd)


class MissingDependencyDialog(PopupDialog):
    """Warning modal shown only when Firejail sandboxing dependencies are missing."""
    def __init__(self, parent=None):
        super().__init__("Sandboxing Dependencies Missing", parent)
        self.setFixedSize(520, 320)

        if parent:
            p_geo = parent.geometry()
            self.move(
                p_geo.x() + (p_geo.width() - 520) // 2,
                p_geo.y() + (p_geo.height() - 320) // 2
            )

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

        distro_name, install_cmd = detect_linux_distro()
        self.install_cmd = install_cmd

        root_layout = self.popup_layout(margins=(24, 20, 24, 20), spacing=14)

        self.setStyleSheet("""
            QDialog {
                background-color: #141417;
                border: 2px solid #ef4444;
                border-radius: 14px;
            }
            QLabel {
                color: #ffffff;
            }
        """)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(12)

        icon_label = QLabel()
        icon_pix = icon_pixmap(QIcon.fromTheme("dialog-warning"), 36)
        if not icon_pix.isNull():
            icon_label.setPixmap(icon_pix)
        header_layout.addWidget(icon_label)

        title_label = QLabel("Sandboxing Dependencies Missing")
        title_label.setStyleSheet("color: #f87171; font-size: 18px; font-weight: bold;")
        header_layout.addWidget(title_label, 1)
        root_layout.addLayout(header_layout)

        body_text = (
            f"<b>Firejail</b> is not installed on your system (<b>{distro_name}</b>).<br>"
            "Without Firejail, the game will run in <b>direct unsandboxed mode</b>.<br><br>"
            "Quick install command for your system:"
        )
        body_label = QLabel(body_text)
        body_label.setWordWrap(True)
        body_label.setStyleSheet("color: #d4d4d8; font-size: 13px;")
        root_layout.addWidget(body_label)

        cmd_layout = QHBoxLayout()
        cmd_box = QLineEdit(install_cmd)
        cmd_box.setReadOnly(True)
        cmd_box.setStyleSheet("""
            QLineEdit {
                background-color: #09090b;
                color: #f4f4f5;
                border: 1px solid #27272a;
                border-radius: 6px;
                font-family: 'Consolas', 'Monaco', monospace;
                font-size: 12px;
                padding: 8px;
            }
        """)
        cmd_layout.addWidget(cmd_box)

        copy_btn = QPushButton("Copy")
        copy_icon = QIcon.fromTheme("edit-copy")
        if not copy_icon.isNull():
            copy_btn.setIcon(copy_icon)
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                color: #ffffff;
                border: 1px solid #2A2A2E;
                border-radius: 6px;
                padding: 8px 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #2A2A2E;
            }
        """)
        copy_btn.clicked.connect(self._copy_command)
        cmd_layout.addWidget(copy_btn)
        root_layout.addLayout(cmd_layout)

        root_layout.addStretch(1)

        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)

        cancel_btn = QPushButton("Cancel Launch")
        cancel_icon = QIcon.fromTheme("process-stop")
        if not cancel_icon.isNull():
            cancel_btn.setIcon(cancel_icon)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                color: #a1a1aa;
                border: none;
                border-radius: 6px;
                padding: 10px 16px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #2A2A2E;
                color: #ffffff;
            }
        """)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        launch_btn = QPushButton("Launch Unsandboxed")
        run_icon = QIcon.fromTheme("system-run")
        if not run_icon.isNull():
            launch_btn.setIcon(run_icon)
        launch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        launch_btn.setStyleSheet("""
            QPushButton {
                background-color: #dc2626;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 10px 18px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #b91c1c;
            }
        """)
        launch_btn.clicked.connect(self.accept)
        btn_layout.addWidget(launch_btn)

        root_layout.addLayout(btn_layout)

    def _copy_command(self):
        cb = QApplication.clipboard()
        if cb:
            cb.setText(self.install_cmd)


class ToastNotification(QFrame):
    """Floating non-blocking toast overlay for smooth status updates."""
    def __init__(self, parent=None, message: str = "", is_error: bool = False, duration_ms: int = 3000):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.SubWindow)
        
        self.setStyleSheet("""
            QFrame {
                background-color: #141414;
                border: none;
                border-radius: 6px;
            }
            QLabel {
                color: #ffffff;
                font-weight: bold;
                font-size: 12px;
                background: transparent;
                border: none;
                padding: 0px;
            }
        """)
        
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(8)
        
        icon_name = "library" if is_error else "shield"
        icon_label = QLabel()
        icon_label.setPixmap(get_app_icon_pixmap(icon_name, 16))
        layout.addWidget(icon_label)
        
        text_label = QLabel(message)
        text_label.setWordWrap(True)
        text_label.setMinimumWidth(0)
        text_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout.addWidget(text_label)
        self.text_label = text_label
        
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._auto_close)
        self.duration_ms = duration_ms
        self._layout_parent = None
        self._detached = False
        self._window_screen_signal = None
        self._screen_signals = []

    def show_toast(self, parent_widget: QWidget):
        self._layout_parent = parent_widget
        self._detached = False
        parent_widget.installEventFilter(self)
        toasts = list(getattr(parent_widget, "_safelauncher_toasts", []))
        toasts = [toast for toast in toasts if toast is not self and toast.isVisible()]
        while len(toasts) >= 3:
            toasts.pop(0).close()
        toasts.append(self)
        parent_widget._safelauncher_toasts = toasts
        window = parent_widget.windowHandle()
        if window is not None and self._window_screen_signal is None:
            self._window_screen_signal = window.screenChanged
            try:
                self._window_screen_signal.connect(self._on_parent_screen_changed)
            except (TypeError, RuntimeError):
                self._window_screen_signal = None
        self._watch_parent_screen()
        self._relayout_toasts(parent_widget)
        self.raise_()
        self.show()
        self.timer.start(self.duration_ms)

    @classmethod
    def _relayout_toasts(cls, parent_widget: QWidget):
        toasts = [
            toast for toast in getattr(parent_widget, "_safelauncher_toasts", [])
            if toast is not None and not toast._detached
        ]
        parent_widget._safelauncher_toasts = toasts
        margin, gap = 18, 10
        # Toasts in a stack share one width so their left edges line up even
        # when their messages have very different lengths.
        max_width = max(1, min(420, parent_widget.width() - 2 * margin))
        bottom = max(margin, parent_widget.height() - margin)
        for toast in reversed(toasts):
            toast.setFixedWidth(max_width)
            text_width = max(0, max_width - 14 - 14 - 16 - 8)
            toast.text_label.setMaximumWidth(text_width)
            toast.adjustSize()
            y = max(margin, bottom - toast.height())
            toast.move(max(margin, parent_widget.width() - toast.width() - margin), y)
            bottom = y - gap

    def _detach_from_stack(self):
        if self._detached:
            return
        self._detached = True
        parent_widget = self._layout_parent
        if parent_widget is None:
            return
        try:
            parent_widget.removeEventFilter(self)
            parent_widget._safelauncher_toasts = [
                toast for toast in getattr(parent_widget, "_safelauncher_toasts", [])
                if toast is not self and not toast._detached
            ]
            self._relayout_toasts(parent_widget)
        except RuntimeError:
            pass
        for signal, slot in self._screen_signals:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._screen_signals.clear()
        if self._window_screen_signal is not None:
            try:
                self._window_screen_signal.disconnect(self._on_parent_screen_changed)
            except (TypeError, RuntimeError):
                pass
            self._window_screen_signal = None

    def _watch_parent_screen(self):
        parent = self._layout_parent
        try:
            window = parent.windowHandle() if parent is not None else None
            screen = window.screen() if window is not None else None
        except RuntimeError:
            screen = None
        for signal, slot in self._screen_signals:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._screen_signals.clear()
        if screen is not None:
            for signal in (screen.availableGeometryChanged, screen.logicalDotsPerInchChanged):
                try:
                    signal.connect(self._on_parent_screen_changed)
                    self._screen_signals.append((signal, self._on_parent_screen_changed))
                except (TypeError, RuntimeError):
                    pass

    def _on_parent_screen_changed(self, *_args):
        if self._layout_parent is not None:
            self._watch_parent_screen()
            self._relayout_toasts(self._layout_parent)

    def eventFilter(self, watched, event):
        if watched is self._layout_parent and event.type() in {
            QEvent.Type.Resize,
        }:
            self._relayout_toasts(self._layout_parent)
        return super().eventFilter(watched, event)

    def _auto_close(self):
        self.hide()
        self._detach_from_stack()
        self.deleteLater()

    def closeEvent(self, event):
        self.timer.stop()
        self._detach_from_stack()
        super().closeEvent(event)


class CustomRemoveDialog(PopupDialog):
    """Custom styled dark confirmation dialog for uninstalling or deleting a game."""
    def __init__(self, game_name: str, parent=None, *, is_archived: bool = False):
        super().__init__("Manage Game", parent)
        self.setFixedWidth(460)
        self.setStyleSheet("""
            QDialog {
                background-color: #18181B;
                border: 1px solid #2A2A2E;
                border-radius: 8px;
            }
            QLabel {
                color: #F4F4F5;
            }
            QPushButton {
                padding: 10px 16px;
                border-radius: 6px;
                font-weight: 500;
                font-size: 12px;
                text-align: left;
            }
        """)

        self.choice = None  # lifecycle action identifier or None

        layout = self.popup_layout(margins=(22, 20, 22, 20), spacing=14)

        title_label = QLabel("Manage Game")
        title_label.setFont(QFont("Arial", 13, QFont.Weight.Bold))
        layout.addWidget(title_label)

        msg_label = QLabel(f"Choose what to do with '<b>{game_name}</b>':")
        msg_label.setWordWrap(True)
        msg_label.setStyleSheet("color: #A1A1AA; font-size: 13px;")
        layout.addWidget(msg_label)

        btn_box = QVBoxLayout()
        btn_box.setSpacing(10)

        btn_uninstall = QPushButton(" Already uninstalled" if is_archived else " Uninstall")
        btn_uninstall.setIcon(get_icon("ph.archive-bold", color="#E5A93D"))
        btn_uninstall.setToolTip(
            "This game is already uninstalled. Use Restore to Library to reinstall its record."
            if is_archived else
            "Remove the game files but keep the SafeLauncher record, statistics, and history."
        )
        btn_uninstall.setStyleSheet("""
            QPushButton {
                background-color: #202024;
                color: #E5A93D;
                border: 1px solid #2A2A2E;
            }
            QPushButton:hover {
                background-color: rgba(229, 169, 61, 0.15);
                border-color: #E5A93D;
                color: #FFFFFF;
            }
        """)
        btn_uninstall.setEnabled(not is_archived)
        if not is_archived:
            btn_uninstall.clicked.connect(self._select_uninstall)

        btn_delete = QPushButton(" Permanently delete")
        btn_delete.setIcon(get_icon("ph.trash-bold", color="#F05D6C"))
        btn_delete.setToolTip(
            "Permanently delete the game files, SafeLauncher entry, local history, and achievements. "
            "Remote cloud save versions are not deleted."
        )
        btn_delete.setStyleSheet("""
            QPushButton {
                background-color: rgba(180, 35, 52, 0.12);
                color: #FF7A85;
                border: 1px solid rgba(240, 93, 108, 0.42);
            }
            QPushButton:hover {
                background-color: rgba(240, 93, 108, 0.24);
                border-color: #FF7A85;
                color: #FFFFFF;
            }
        """)
        btn_delete.clicked.connect(self._select_permanent_delete)

        btn_cancel = QPushButton("Cancel")
        btn_cancel.setStyleSheet("""
            QPushButton {
                background-color: #202024;
                color: #A1A1AA;
                border: 1px solid #2A2A2E;
                text-align: center;
            }
            QPushButton:hover {
                background-color: #2A2A2E;
                color: #F4F4F5;
            }
        """)
        btn_cancel.clicked.connect(self.reject)

        btn_box.addWidget(btn_uninstall)
        btn_box.addWidget(btn_delete)
        btn_box.addWidget(btn_cancel)
        layout.addLayout(btn_box)

    def _select_uninstall(self):
        if QMessageBox.question(
            self,
            "Uninstall game?",
            "This removes the game files from disk but keeps the SafeLauncher record, "
            "playtime, favorites, achievements, and profile history. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.choice = 'uninstall'
        self.accept()

    def _select_permanent_delete(self):
        if QMessageBox.warning(
            self,
            "Permanently delete game?",
            "This permanently deletes the game files, SafeLauncher entry, achievements, "
            "playtime, and profile history. Remote cloud save versions are not deleted. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.choice = 'delete_all_data'
        self.accept()


class ManageCollectionGamesDialog(PopupDialog):
    """Sleek modal allowing the user to check/uncheck games that belong to a collection."""
    def __init__(self, collection_name: str, all_games: list, current_member_ids: set, parent=None):
        super().__init__(f"Manage Collection: {collection_name}", parent)
        self.collection_name = collection_name
        self.all_games = all_games
        self.member_ids = set(current_member_ids)
        self._selected_game_ids: set = set()
        self.resize(520, 560)
        self.setMinimumSize(420, 400)
        self.setSizeGripEnabled(True)
        self.setStyleSheet("""
            QDialog {
                background-color: #121418;
                color: #ffffff;
            }
            QLabel { color: #e4e4e7; }
            QLineEdit {
                background: #181a20;
                color: #ffffff;
                border: none;
                padding: 6px 10px;
                font-size: 12px;
            }
            QCheckBox {
                color: #e4e4e7;
                font-size: 13px;
                font-weight: 500;
                padding: 6px 8px;
                spacing: 8px;
            }
            QCheckBox:hover {
                background: #1a1d24;
                border-radius: 4px;
            }
            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                border-radius: 4px;
                border: none;
                background: #181a20;
            }
            QCheckBox::indicator:checked {
                background: #0284c7;
                border-color: #3B9FE8;
            }
            QPushButton {
                background: #27272a;
                color: #ffffff;
                border: none;
                padding: 8px 16px;
                font-weight: bold;
                font-size: 12px;
            }
            QPushButton:hover { background: #2A2A2E; }
        """)

        layout = self.popup_layout(margins=(20, 18, 20, 18), spacing=12)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        header = QLabel(f"Manage Collection: {collection_name}")
        header.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        header.setStyleSheet("color: #3B9FE8;")
        layout.addWidget(header)

        sub = QLabel("Select which games should belong to this collection:")
        sub.setStyleSheet("color: #a1a1aa; font-size: 12px;")
        layout.addWidget(sub)

        # Search filter box
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Filter games...")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self._filter_list)
        layout.addWidget(self.search_box)

        # Scrollable checkboxes
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("QScrollArea { background: #15171d; border: none; }")

        self.list_container = QWidget()
        self.list_container.setStyleSheet("background: transparent;")
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(10, 10, 10, 10)
        self.list_layout.setSpacing(4)

        self.checkboxes = []
        for g in sorted(self.all_games, key=lambda x: str(x[1]).lower()):
            g_id = g[0]
            g_name = g[1]
            cb = QCheckBox(f"{g_name}")
            cb.setChecked(g_id in self.member_ids)
            cb.setProperty("game_id", g_id)
            cb.setProperty("game_name", g_name)
            self.checkboxes.append(cb)
            self.list_layout.addWidget(cb)

        self.list_layout.addStretch()
        self.scroll.setWidget(self.list_container)
        layout.addWidget(self.scroll, 1)

        # Bottom buttons
        btn_row = QHBoxLayout()
        btn_select_all = QPushButton("Select All")
        btn_select_all.clicked.connect(lambda: self._set_all_checked(True))
        btn_clear = QPushButton("Clear All")
        btn_clear.clicked.connect(lambda: self._set_all_checked(False))
        btn_row.addWidget(btn_select_all)
        btn_row.addWidget(btn_clear)
        btn_row.addStretch()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        btn_save = QPushButton("Save Collection")
        btn_save.setStyleSheet("QPushButton { background: #0284c7; color: #ffffff; border: none; } QPushButton:hover { background: #0369a1; }")
        btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(btn_save)

        layout.addLayout(btn_row)

    def _on_save(self):
        try:
            self._selected_game_ids = {cb.property("game_id") for cb in self.checkboxes if cb.isChecked()}
        except RuntimeError:
            pass
        self.accept()

    def _filter_list(self, query: str):
        q = query.strip().lower()
        for cb in self.checkboxes:
            name = str(cb.property("game_name") or "").lower()
            cb.setVisible(not q or q in name)

    def _set_all_checked(self, checked: bool):
        for cb in self.checkboxes:
            if cb.isVisible():
                cb.setChecked(checked)

    def get_selected_game_ids(self) -> set:
        if self._selected_game_ids:
            return set(self._selected_game_ids)
        try:
            return {cb.property("game_id") for cb in self.checkboxes if cb.isChecked()}
        except RuntimeError:
            return set(self._selected_game_ids)


class CreateCollectionDialog(PopupDialog):
    """Custom frameless modal window for creating a new game collection."""
    def __init__(self, parent=None):
        super().__init__("New Collection", parent)
        self.setFixedSize(440, 230)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(20, 10, 20, 18)
        body_layout.setSpacing(14)

        desc = QLabel("Enter a name for your collection to categorize your games:")
        desc.setStyleSheet("color: #94a3b8; font-size: 12px; background: transparent;")
        desc.setWordWrap(True)
        body_layout.addWidget(desc)

        self.collection_name_result = ""
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. RPGs, Backlog, Favorites, Co-op...")
        self.name_input.setFixedHeight(38)
        self.name_input.setStyleSheet("""
            QLineEdit {
                background: #181d28;
                color: #ffffff;
                border: none;
                padding: 0 12px;
                font-size: 13px;
                font-weight: bold;
            }
            QLineEdit:focus {
                border: none;
            }
        """)
        self.name_input.returnPressed.connect(self._on_confirm)
        body_layout.addWidget(self.name_input)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.setFixedHeight(34)
        btn_cancel.setStyleSheet("""
            QPushButton {
                background: #1e2433;
                color: #94a3b8;
                border: none;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: bold;
                font-size: 12px;
                text-align: center;
            }
            QPushButton:hover { background: #2A2A2E; color: #ffffff; }
        """)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        self.btn_create = QPushButton("Create Collection")
        self.btn_create.setFixedHeight(34)
        self.btn_create.setStyleSheet("""
            QPushButton {
                background: #0284c7;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 0 18px;
                font-weight: bold;
                font-size: 12px;
                text-align: center;
            }
            QPushButton:hover { background: #0369a1; }
        """)
        self.btn_create.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.btn_create)

        body_layout.addLayout(btn_row)
        self.popup_layout(margins=(20, 14, 20, 18), spacing=10).addWidget(body)

    def showEvent(self, event):
        super().showEvent(event)
        self.name_input.setFocus()

    def _on_confirm(self):
        name = self.name_input.text().strip()
        if name:
            # PopupDialog deletes its children as it closes. Snapshot the
            # result before accept() so callers never read a deleted QLineEdit.
            self.collection_name_result = name
            self.accept()

    def get_collection_name(self) -> str:
        if self.collection_name_result:
            return self.collection_name_result
        return self.name_input.text().strip()


class RenameCollectionDialog(CreateCollectionDialog):
    """Custom modal window for renaming an existing game collection."""
    def __init__(self, current_name: str, parent=None):
        super().__init__(parent)
        self.title_bar.set_title("Rename Collection")
        self.name_input.setText(current_name)
        self.name_input.selectAll()
        self.btn_create.setText("Save Name")
