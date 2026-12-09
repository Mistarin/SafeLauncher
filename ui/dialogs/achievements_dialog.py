"""
Dedicated Game Achievements Viewer Dialog for SafeLauncher.
Apple macOS / iOS styled dark glass interface featuring:
- Hero game banner & metadata header
- 3 Glass metric counter cards (Unlocked, Completion %, Locked)
- Segmented pill filter controls (All, Unlocked, Locked, Secret)
- Search bar with instant filtering & sort controls
- Polished achievement cards with high-fidelity badges and rich tooltips
- Spoiler protection with interactive reveal animations
"""

from __future__ import annotations

import os
import html
from typing import Optional, List, Dict, Any

from PyQt6.QtCore import Qt, QSize
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QScrollArea, QFrame, QProgressBar, QButtonGroup,
    QComboBox, QSizePolicy
)
from PyQt6.QtGui import QPixmap, QColor, QPainter, QPainterPath

from database import GameDatabase
from core.achievement_schema import SteamAchievementFetcherWorker
from core.achievement_providers import AchievementAvailability
from core.achievement_resource_service import AchievementResourceService, AchievementTarget
from core.logger import get_logger
from core.date_formatting import format_datetime_timestamp
from core.request_contracts import RequestKey, RequestPriority, ResourceResult, ResourceStatus
from ui.icons import get_icon, get_icon_pixmap
from ui.components.popup_shell import PopupDialog
from ui.resource_binding import ResourceBinding, bind_request

logger = get_logger("AchievementsDialog")


def create_rounded_pixmap(src_pixmap: QPixmap, size: QSize, radius: int = 12) -> QPixmap:
    """Return a crisp antialiased rounded pixmap."""
    if not src_pixmap or src_pixmap.isNull() or size.width() <= 0 or size.height() <= 0:
        return src_pixmap if src_pixmap else QPixmap()
    
    try:
        scaled = src_pixmap.scaled(
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation
        )
        if scaled.isNull():
            return src_pixmap
        
        out = QPixmap(size)
        out.fill(Qt.GlobalColor.transparent)
        
        painter = QPainter(out)
        if not painter.isActive():
            return scaled
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        
        path = QPainterPath()
        path.addRoundedRect(0, 0, size.width(), size.height(), radius, radius)
        painter.setClipPath(path)
        
        x_offset = max(0, (scaled.width() - size.width()) // 2)
        y_offset = max(0, (scaled.height() - size.height()) // 2)
        painter.drawPixmap(0, 0, scaled, x_offset, y_offset, size.width(), size.height())
        painter.end()
        return out
    except Exception as e:
        logger.debug(f"Error in create_rounded_pixmap: {e}")
        return src_pixmap


class MetricCard(QFrame):
    """Apple-styled frosted glass metric counter card."""
    def __init__(self, title: str, value: str, subtext: str, accent_color: str = "#35C98A", parent=None):
        super().__init__(parent)
        self.setObjectName("metricCard")
        self.setStyleSheet("""
            QFrame#metricCard {
                background-color: #18181B;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 12px;
                padding: 10px 14px;
            }
            QFrame#metricCard:hover {
                background-color: #202024;
                border-color: rgba(255, 255, 255, 0.14);
            }
        """)
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(6)

        dot = QLabel("•")
        dot.setStyleSheet(f"color: {accent_color}; font-size: 16px; font-weight: bold; background: transparent;")
        header_layout.addWidget(dot)

        self.title_lbl = QLabel(title.upper())
        self.title_lbl.setStyleSheet("color: #A1A1AA; font-size: 10px; font-weight: 700; letter-spacing: 0.8px; background: transparent;")
        header_layout.addWidget(self.title_lbl)
        header_layout.addStretch()

        layout.addLayout(header_layout)

        self.val_lbl = QLabel(value)
        self.val_lbl.setStyleSheet("color: #FFFFFF; font-size: 20px; font-weight: 800; background: transparent;")
        layout.addWidget(self.val_lbl)

        self.sub_lbl = QLabel(subtext)
        self.sub_lbl.setStyleSheet("color: #71717A; font-size: 11px; background: transparent;")
        layout.addWidget(self.sub_lbl)

    def update_values(self, value: str, subtext: str):
        self.val_lbl.setText(value)
        self.sub_lbl.setText(subtext)


class AppleAchievementCard(QFrame):
    """Polished Apple-styled achievement card with rich tooltips and spoiler protection."""
    def __init__(self, ach: Dict[str, Any], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.ach = ach
        self.revealed = False
        self._build_ui()

    def _build_ui(self):
        unlocked = bool(self.ach.get("unlocked", False))
        hidden = bool(self.ach.get("hidden", False)) and not unlocked
        api_name = self.ach.get("api_name", "UNKNOWN")
        display_name = self.ach.get("display_name", api_name)
        description = self.ach.get("description", "") or "No description available."
        unlock_time = float(self.ach.get("unlock_time", 0.0) or 0.0)
        verified = bool(self.ach.get("verified", False))

        self.setObjectName("appleAchievementCard")
        
        border_css = "rgba(48, 209, 88, 0.25)" if unlocked else "rgba(255, 255, 255, 0.06)"
        bg_css = "rgba(48, 209, 88, 0.04)" if unlocked else "rgba(255, 255, 255, 0.025)"
        hover_border_css = "rgba(48, 209, 88, 0.45)" if unlocked else "rgba(255, 255, 255, 0.15)"

        self.setStyleSheet(f"""
            QFrame#appleAchievementCard {{
                background-color: {bg_css};
                border: 1px solid {border_css};
                border-radius: 12px;
            }}
            QFrame#appleAchievementCard:hover {{
                background-color: #18181B;
                border: 1px solid {hover_border_css};
            }}
        """)

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 12, 14, 12)
        layout.setSpacing(14)

        # 1. Badge Icon Container
        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(52, 52)
        self.icon_lbl.setStyleSheet("background: transparent; border: none;")

        self._refresh_badge_icon()

        layout.addWidget(self.icon_lbl)

        # 2. Text Details
        text_layout = QVBoxLayout()
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(3)

        # Header and status are deliberately separate rows.  Keeping the pill
        # out of the title row means long achievement names can wrap instead
        # of being squeezed into a single line or clipped by the badge.
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(6)

        title_text = "Secret Achievement" if hidden and not self.revealed else display_name
        self.title_lbl = QLabel(title_text)
        title_color = "#FFFFFF" if unlocked else "#C7C7CC"
        self.title_lbl.setStyleSheet(f"color: {title_color}; font-size: 13px; font-weight: 700; background: transparent;")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.title_lbl.setToolTip("Secret Achievement" if (hidden and not self.revealed) else str(display_name))
        header_row.addWidget(self.title_lbl)
        text_layout.addLayout(header_row)

        # Status Pill
        if unlocked and not verified:
            status_text = "UNVERIFIED"
            pill_style = "background-color: rgba(255, 159, 10, 0.15); color: #E5A93D; border: 1px solid rgba(255, 159, 10, 0.3);"
        elif unlocked and unlock_time > 1000:
            dt_str = format_datetime_timestamp(unlock_time, "%H:%M")
            status_text = f"UNLOCKED {dt_str}"
            pill_style = "background-color: rgba(48, 209, 88, 0.15); color: #35C98A; border: 1px solid rgba(48, 209, 88, 0.3);"
        elif unlocked:
            status_text = "UNLOCKED"
            pill_style = "background-color: rgba(48, 209, 88, 0.15); color: #35C98A; border: 1px solid rgba(48, 209, 88, 0.3);"
        elif hidden and not self.revealed:
            status_text = "SECRET"
            pill_style = "background-color: rgba(10, 132, 255, 0.12); color: #3B9FE8; border: 1px solid rgba(10, 132, 255, 0.25);"
        else:
            status_text = "LOCKED"
            pill_style = "background-color: #18181B; color: #A1A1AA; border: 1px solid rgba(255, 255, 255, 0.08);"

        self.pill_lbl = QLabel(f" {status_text} ")
        self.pill_lbl.setStyleSheet(f"{pill_style} font-size: 9px; font-weight: 700; border-radius: 4px; padding: 2px 6px; letter-spacing: 0.5px;")
        self.pill_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.addWidget(self.pill_lbl)
        status_row.addStretch()
        text_layout.addLayout(status_row)

        # Description
        if hidden and not self.revealed:
            desc_text = "Details for this achievement are hidden until unlocked in gameplay."
        else:
            desc_text = description

        self.desc_lbl = QLabel(desc_text)
        self.desc_lbl.setStyleSheet("color: #A1A1AA; font-size: 11px; background: transparent;")
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setMinimumWidth(0)
        self.desc_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.desc_lbl.setToolTip(desc_text)
        text_layout.addWidget(self.desc_lbl)

        layout.addLayout(text_layout, 1)

        # 3. Reveal Button for Hidden Achievements
        if hidden:
            self.btn_reveal = QPushButton("Reveal")
            self.btn_reveal.setFixedHeight(26)
            self.btn_reveal.setStyleSheet("""
                QPushButton {
                    background-color: #202024;
                    color: #3B9FE8;
                    border: 1px solid rgba(10, 132, 255, 0.3);
                    border-radius: 13px;
                    padding: 0 12px;
                    font-size: 11px;
                    font-weight: 600;
                }
                QPushButton:hover {
                    background-color: rgba(10, 132, 255, 0.2);
                    color: #FFFFFF;
                }
            """)
            self.btn_reveal.clicked.connect(self._toggle_reveal)
            layout.addWidget(self.btn_reveal)

        # 4. Rich Formatted Tooltip
        self._update_rich_tooltip()

    def _refresh_badge_icon(self) -> None:
        unlocked = bool(self.ach.get("unlocked", False))
        # Never use a colored/unlocked badge as the locked badge fallback.
        icon_path = self.ach.get("icon_path") if unlocked else self.ach.get("icongray_path")
        if icon_path and os.path.isfile(icon_path):
            raw_pix = QPixmap(icon_path)
            if not raw_pix.isNull():
                self.icon_lbl.setPixmap(create_rounded_pixmap(raw_pix, QSize(52, 52), radius=10))
                return

        fallback = QPixmap(52, 52)
        fallback.fill(Qt.GlobalColor.transparent)
        painter = QPainter(fallback)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#063D24" if unlocked else "#1C1C1E"))
        painter.setPen(QColor("#35C98A" if unlocked else "#3A3A3C"))
        painter.drawRoundedRect(1, 1, 50, 50, 10, 10)
        ico = get_icon_pixmap(
            "ph.trophy-fill" if unlocked else "ph.lock-simple-bold",
            26 if unlocked else 24,
            color="#35C98A" if unlocked else "#71717A",
        )
        painter.drawPixmap((52 - ico.width()) // 2, (52 - ico.height()) // 2, ico)
        painter.end()
        self.icon_lbl.setPixmap(fallback)

    def set_icon_paths(self, paths: Dict[str, Any]) -> None:
        """Apply asynchronously materialized local icon paths to this card."""
        self.ach.update(paths)
        self._refresh_badge_icon()

    def _update_rich_tooltip(self):
        unlocked = bool(self.ach.get("unlocked", False))
        api_name = self.ach.get("api_name", "UNKNOWN")
        display_name = self.ach.get("display_name", api_name)
        description = self.ach.get("description", "") or "No description available."
        unlock_time = float(self.ach.get("unlock_time", 0.0) or 0.0)
        hidden = bool(self.ach.get("hidden", False))

        if unlocked and unlock_time > 1000:
            dt_str = format_datetime_timestamp(unlock_time, "%H:%M:%S")
            source_text = "Previously verified record" if self.ach.get("verified") else "Local source · unverified"
            source_color = "#35C98A" if self.ach.get("verified") else "#E5A93D"
            time_line = f"<p style='color: {source_color}; font-weight: bold; margin-top: 6px;'>Unlocked on {dt_str} · {source_text}</p>"
        elif unlocked:
            source_text = "Previously verified record" if self.ach.get("verified") else "Local source · unverified"
            source_color = "#35C98A" if self.ach.get("verified") else "#E5A93D"
            time_line = f"<p style='color: {source_color}; font-weight: bold; margin-top: 6px;'>Unlocked · {source_text}</p>"
        elif hidden:
            time_line = "<p style='color: #3B9FE8; font-weight: bold; margin-top: 6px;'>Secret Achievement</p>"
        else:
            time_line = "<p style='color: #A1A1AA; font-weight: bold; margin-top: 6px;'>Locked</p>"

        masked = bool(hidden and not self.revealed)
        tip_title = "Secret Achievement" if masked else display_name
        tip_desc = "Details for this achievement are hidden until unlocked in gameplay." if masked else description
        api_row = "" if masked else f"<p style='color: #94949E; font-size: 9px; margin: 4px 0 0 0;'>API Name: <code>{html.escape(api_name)}</code></p>"
        tip_html = f"""
        <div style='background-color: #1C1C1E; color: #FFFFFF; font-family: sans-serif; padding: 4px;'>
            <b style='font-size: 13px; color: #F5F5F7;'>{html.escape(tip_title)}</b>
            <p style='color: #A1A1AA; font-size: 11px; margin: 4px 0 0 0;'>{html.escape(tip_desc)}</p>
            {api_row}
            {time_line}
        </div>
        """
        self.setToolTip(tip_html)

    def _toggle_reveal(self):
        self.revealed = not self.revealed
        display_name = self.ach.get("display_name", self.ach.get("api_name", ""))
        desc_text = self.ach.get("description", "") or "No description available."
        
        if self.revealed:
            self.title_lbl.setText(display_name)
            self.desc_lbl.setText(desc_text)
            self.title_lbl.setToolTip(str(display_name))
            self.desc_lbl.setToolTip(str(desc_text))
            if hasattr(self, "btn_reveal"):
                self.btn_reveal.setText("Hide")
                self.btn_reveal.setStyleSheet("""
                    QPushButton {
                        background-color: #18181B;
                        color: #A1A1AA;
                        border: 1px solid rgba(255, 255, 255, 0.1);
                        border-radius: 13px;
                        padding: 0 12px;
                        font-size: 11px;
                        font-weight: 600;
                    }
                    QPushButton:hover {
                        background-color: #252B35;
                        color: #FFFFFF;
                    }
                """)
        else:
            hidden_desc = "Details for this achievement are hidden until unlocked in gameplay."
            self.title_lbl.setText("Secret Achievement")
            self.desc_lbl.setText(hidden_desc)
            self.title_lbl.setToolTip("Secret Achievement")
            self.desc_lbl.setToolTip(hidden_desc)
            if hasattr(self, "btn_reveal"):
                self.btn_reveal.setText("Reveal")
                self.btn_reveal.setStyleSheet("""
                    QPushButton {
                        background-color: #202024;
                        color: #3B9FE8;
                        border: 1px solid rgba(10, 132, 255, 0.3);
                        border-radius: 13px;
                        padding: 0 12px;
                        font-size: 11px;
                        font-weight: 600;
                    }
                    QPushButton:hover {
                        background-color: rgba(10, 132, 255, 0.2);
                        color: #FFFFFF;
                    }
                """)
        self._update_rich_tooltip()


# Backward compatibility alias
AchievementCard = AppleAchievementCard


class AchievementsDialog(PopupDialog):
    """
    Apple macOS styled Game Achievements Viewer.
    Features frosted glass metric cards, segmented filter pills, search, and rich tooltips.
    """
    def __init__(
        self,
        game: Any,
        db: GameDatabase,
        parent: Optional[QWidget] = None,
        request_manager=None,
        *,
        library_service=None,
    ):
        initial_name = (
            game[1] if isinstance(game, (tuple, list)) else
            game.get("name", "Achievements") if isinstance(game, dict) else
            getattr(game, "name", "Achievements")
        )
        super().__init__(f"Achievements - {initial_name}", parent)
        self.game = game
        self.db = db
        self.library_service = library_service or getattr(parent, "library_service", None)
        self.request_manager = request_manager
        self.achievement_resource_service = getattr(
            parent, "achievement_resource_service", None
        )
        if self.achievement_resource_service is None and request_manager is not None:
            self.achievement_resource_service = AchievementResourceService(request_manager)

        if isinstance(game, (list, tuple)):
            self.game_id = game[0]
            self.game_name = game[1]
            self.game_path = game[2] if len(game) > 2 else ""
            self.game_steam_id = str(game[6]) if len(game) > 6 and game[6] else ""
            self.game_banner = game[5] if len(game) > 5 and game[5] else ""
            self.game_proton_path = game[12] if len(game) > 12 and game[12] else ""
        elif isinstance(game, dict):
            self.game_id = game.get("id", 0)
            self.game_name = game.get("name", "Unknown Game")
            self.game_path = game.get("path", "")
            self.game_steam_id = str(game.get("steam_id", "") or "")
            self.game_banner = game.get("banner_url", "")
            self.game_proton_path = game.get("proton_path", "")
        else:
            self.game_id = getattr(game, "id", 0)
            self.game_name = getattr(game, "name", "Unknown Game")
            self.game_path = getattr(game, "path", "")
            self.game_steam_id = str(getattr(game, "steam_id", "") or "")
            self.game_banner = getattr(game, "banner_url", "")
            self.game_proton_path = getattr(game, "proton_path", "")

        self.achievements: List[Dict[str, Any]] = []
        self.current_filter = "all"
        self.search_query = ""
        self.sort_mode = "unlocked_first"
        self.fetch_worker = None
        self._schema_binding: ResourceBinding | None = None
        self._schema_request_key: RequestKey | None = None
        self._icon_bindings: list[ResourceBinding] = []
        self._icon_items_by_key: dict[RequestKey, Dict[str, Any]] = {}
        self._achievement_cards: dict[str, AppleAchievementCard] = {}
        self._close_requested = False
        self._pending_result = None
        self._last_resolution = None

        self.resize(780, 680)
        self.setMinimumSize(680, 540)
        
        self.setStyleSheet("""
            QDialog {
                background-color: #0B0B0E;
                color: #FFFFFF;
            }
            QScrollArea {
                background: transparent;
                border: none;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 8px;
                margin: 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                min-height: 20px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(255, 255, 255, 0.25);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QLineEdit {
                background-color: #18181B;
                border: 1px solid rgba(255, 255, 255, 0.09);
                border-radius: 10px;
                padding: 7px 14px;
                color: #FFFFFF;
                font-size: 13px;
            }
            QLineEdit:focus {
                background-color: #202024;
                border: 1px solid #3B9FE8;
            }
            QComboBox {
                background-color: #18181B;
                border: 1px solid rgba(255, 255, 255, 0.09);
                border-radius: 10px;
                padding: 6px 12px;
                color: #E5E5EA;
                font-size: 12px;
                font-weight: 500;
            }
            QComboBox::drop-down {
                border: none;
                width: 20px;
            }
            QComboBox QAbstractItemView {
                background-color: #1C1C1E;
                border: 1px solid rgba(255, 255, 255, 0.1);
                selection-background-color: #3B9FE8;
                color: #FFFFFF;
                border-radius: 8px;
                padding: 4px;
            }
        """)

        self._build_ui()
        self._load_and_sync_achievements()

    def closeEvent(self, event):
        """Do not destroy a dialog-owned resolver while its QThread runs."""
        self._close_managed_schema_binding()
        self._close_icon_bindings()
        worker = self.fetch_worker
        if worker is not None and worker.isRunning():
            self._close_requested = True
            self._pending_result = 0
            worker.requestInterruption()
            self.hide()
            self._connect_deferred_close(worker)
            event.ignore()
            return
        super().closeEvent(event)

    def _connect_deferred_close(self, worker) -> None:
        """Attach exactly one completion callback to the active resolver."""
        try:
            worker.finished.disconnect(self._finish_deferred_close)
        except (TypeError, RuntimeError):
            pass
        try:
            worker.finished.connect(self._finish_deferred_close)
        except RuntimeError:
            pass

    def _finish_deferred_close(self):
        worker = self.fetch_worker
        if worker is not None and worker.isRunning():
            return
        if self._close_requested:
            self._close_requested = False
            result = 0 if self._pending_result is None else self._pending_result
            self._pending_result = None
            super().done(result)

    def done(self, result: int) -> None:
        """Defer accept/reject until the resolver has stopped emitting."""
        self._close_managed_schema_binding()
        self._close_icon_bindings()
        worker = self.fetch_worker
        if worker is not None and worker.isRunning():
            self._close_requested = True
            self._pending_result = result
            worker.requestInterruption()
            self.hide()
            self._connect_deferred_close(worker)
            return
        super().done(result)

    def _set_resolution_status(self, resolution):
        """Keep schema availability separate from unlock-state availability."""
        schema_available = resolution.availability == AchievementAvailability.AVAILABLE
        state_available = bool(getattr(resolution, "state_available", False))
        state = getattr(resolution, "state", {}) or {}
        pending = getattr(resolution, "pending_state", {}) or {}
        verified = getattr(resolution, "state_provenance", "") == "steam_verified"
        if schema_available and state_available and state:
            text = " Prior verified record " if verified else " Local state · unverified "
            style = "background: rgba(48, 209, 88, 0.12); color: #35C98A; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;" if verified else "background: rgba(255, 159, 10, 0.15); color: #E5A93D; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        elif schema_available and state_available and pending:
            text = " State found · records need validation "
            style = "background: rgba(255, 159, 10, 0.15); color: #E5A93D; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        elif schema_available and state_available:
            text = " Local state found · 0 unlocked "
            style = "background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        elif schema_available:
            text = " Definitions available · state file not found "
            style = "background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        elif state:
            text = " Local state · definitions unavailable "
            style = "background: rgba(255, 159, 10, 0.15); color: #E5A93D; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        elif state_available:
            text = " State file found · definitions unavailable "
            style = "background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        else:
            text = " Achievement data unavailable "
            style = "background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;"
        self.status_tag.setText(text)
        self.status_tag.setStyleSheet(style)
        details = []
        reason = str(getattr(resolution, "reason", "") or "").strip()
        state_path = getattr(resolution, "state_path", None)
        if reason:
            details.append(reason)
        if state_path:
            details.append(f"Local state file: {state_path}")
        adapter = str(getattr(resolution, "state_adapter", "") or "").strip()
        if adapter:
            details.append(f"Detected format: {adapter}")
        selection_reason = str(getattr(resolution, "state_selection_reason", "") or "").strip()
        if selection_reason:
            details.append(f"Selection: {selection_reason}")
        contributing_paths = list(getattr(resolution, "state_contributing_paths", []) or [])
        if len(contributing_paths) > 1:
            details.append("Matching state sources: " + "; ".join(contributing_paths[:8]))
        elif not state_available:
            details.append("No supported local achievement state file was found.")
        if getattr(resolution, "state_ambiguous", False):
            details.append("More than one candidate state file was found; the selected file may not be the one this game updates.")
        if state_available and not state:
            details.append("The selected local state file parsed successfully but contains no unlocked achievement records.")
        self.status_tag.setToolTip("\n".join(details) or text.strip())

    def _build_ui(self):
        main_layout = self.popup_layout(margins=(24, 20, 24, 20), spacing=16)

        # -------------------------------------------------------------
        # 1. Header Hero Card with Game Title & Sync Action
        # -------------------------------------------------------------
        hero_frame = QFrame()
        hero_frame.setStyleSheet("""
            QFrame {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 rgba(255, 255, 255, 0.05), stop:1 rgba(255, 255, 255, 0.02));
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 14px;
                padding: 12px 16px;
            }
        """)
        hero_layout = QHBoxLayout(hero_frame)
        hero_layout.setContentsMargins(12, 8, 12, 8)
        hero_layout.setSpacing(16)

        # Game Cover thumbnail
        self.cover_lbl = QLabel()
        self.cover_lbl.setFixedSize(48, 64)
        self.cover_lbl.setStyleSheet("background-color: transparent;")
        loaded_cover = False
        if self.game_banner and os.path.isfile(self.game_banner):
            pix = QPixmap(self.game_banner)
            if not pix.isNull():
                self.cover_lbl.setPixmap(create_rounded_pixmap(pix, QSize(48, 64), radius=6))
                loaded_cover = True
        if not loaded_cover:
            fb = QPixmap(48, 64)
            fb.fill(Qt.GlobalColor.transparent)
            painter = QPainter(fb)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor("#1C1C1E"))
            painter.setPen(QColor(255, 255, 255, 25))
            painter.drawRoundedRect(0, 0, 48, 64, 6, 6)
            ico = get_icon_pixmap("ph.game-controller-bold", 24, color="#71717A")
            painter.drawPixmap(12, 20, ico)
            painter.end()
            self.cover_lbl.setPixmap(fb)
        hero_layout.addWidget(self.cover_lbl)

        # Title & Sub-pills
        title_vbox = QVBoxLayout()
        title_vbox.setContentsMargins(0, 0, 0, 0)
        title_vbox.setSpacing(4)

        self.title_lbl = QLabel(self.game_name)
        self.title_lbl.setStyleSheet("font-size: 19px; font-weight: 800; color: #FFFFFF; background: transparent;")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.title_lbl.setToolTip(str(self.game_name))
        title_vbox.addWidget(self.title_lbl)

        sub_row = QHBoxLayout()
        sub_row.setContentsMargins(0, 0, 0, 0)
        sub_row.setSpacing(8)

        if self.game_steam_id:
            appid_pill = QLabel(f" Steam AppID: {self.game_steam_id} ")
            appid_pill.setStyleSheet("background: #202024; color: #A1A1AA; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
            sub_row.addWidget(appid_pill)

        self.status_tag = QLabel(" Synchronized ")
        self.status_tag.setStyleSheet("background: rgba(48, 209, 88, 0.12); color: #35C98A; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
        sub_row.addWidget(self.status_tag)
        sub_row.addStretch()

        title_vbox.addLayout(sub_row)
        hero_layout.addLayout(title_vbox, 1)

        # Sync / Refresh Button
        self.btn_refresh = QPushButton("Sync Achievements")
        self.btn_refresh.setIcon(get_icon("ph.arrows-clockwise-bold", color="#FFFFFF"))
        self.btn_refresh.setIconSize(QSize(14, 14))
        self.btn_refresh.setFixedHeight(34)
        self.btn_refresh.setStyleSheet("""
            QPushButton {
                background-color: #202024;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 8px;
                padding: 0 16px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.14);
                border-color: rgba(255, 255, 255, 0.22);
            }
            QPushButton:pressed {
                background-color: #18181B;
            }
        """)
        self.btn_refresh.clicked.connect(lambda: self._load_and_sync_achievements(force=True))
        hero_layout.addWidget(self.btn_refresh)

        main_layout.addWidget(hero_frame)

        # -------------------------------------------------------------
        # 2. Apple Glass Metric Counters Row
        # -------------------------------------------------------------
        metrics_layout = QHBoxLayout()
        metrics_layout.setContentsMargins(0, 0, 0, 0)
        metrics_layout.setSpacing(12)

        self.card_unlocked = MetricCard("Unlocked", "0", "0 of 0 Badges", accent_color="#35C98A")
        self.card_progress = MetricCard("Progress", "0%", "Completion Rate", accent_color="#3B9FE8")
        self.card_locked = MetricCard("Locked", "0", "Remaining Badges", accent_color="#A1A1AA")

        metrics_layout.addWidget(self.card_unlocked)
        metrics_layout.addWidget(self.card_progress)
        metrics_layout.addWidget(self.card_locked)

        main_layout.addLayout(metrics_layout)

        # Sleek Apple-style Progress Bar
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setStyleSheet("""
            QProgressBar {
                background-color: #202024;
                border: none;
                border-radius: 3px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #35C98A, stop:1 #35C98A);
                border-radius: 3px;
            }
        """)
        main_layout.addWidget(self.progress_bar)

        # -------------------------------------------------------------
        # 3. Apple Segmented Control Filter Tabs & Search
        # -------------------------------------------------------------
        controls_layout = QHBoxLayout()
        controls_layout.setContentsMargins(0, 4, 0, 0)
        controls_layout.setSpacing(10)

        # Segmented Control Container
        seg_container = QFrame()
        seg_container.setStyleSheet("""
            QFrame {
                background-color: #18181B;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 9px;
                padding: 2px;
            }
        """)
        seg_layout = QHBoxLayout(seg_container)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)

        self.btn_tab_all = self._create_segment_button("All", is_checked=True)
        self.btn_tab_unlocked = self._create_segment_button("Unlocked")
        self.btn_tab_locked = self._create_segment_button("Locked")
        self.btn_tab_secret = self._create_segment_button("Secret")

        self.segment_group = QButtonGroup(self)
        self.segment_group.addButton(self.btn_tab_all, 0)
        self.segment_group.addButton(self.btn_tab_unlocked, 1)
        self.segment_group.addButton(self.btn_tab_locked, 2)
        self.segment_group.addButton(self.btn_tab_secret, 3)

        seg_layout.addWidget(self.btn_tab_all)
        seg_layout.addWidget(self.btn_tab_unlocked)
        seg_layout.addWidget(self.btn_tab_locked)
        seg_layout.addWidget(self.btn_tab_secret)

        self.segment_group.idClicked.connect(self._on_filter_changed)
        controls_layout.addWidget(seg_container)

        controls_layout.addStretch()

        # Sort combo
        self.combo_sort = QComboBox()
        self.combo_sort.addItem("Default Order", "default")
        self.combo_sort.addItem("Unlocked First", "unlocked_first")
        self.combo_sort.addItem("Name (A-Z)", "name_asc")
        initial_sort_idx = self.combo_sort.findData(self.sort_mode)
        if initial_sort_idx >= 0:
            self.combo_sort.setCurrentIndex(initial_sort_idx)
        self.combo_sort.currentIndexChanged.connect(self._on_sort_changed)
        controls_layout.addWidget(self.combo_sort)

        # Search Bar
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter achievements...")
        self.search_edit.setFixedWidth(210)
        self.search_edit.textChanged.connect(self._on_search_changed)
        controls_layout.addWidget(self.search_edit)

        main_layout.addLayout(controls_layout)

        # -------------------------------------------------------------
        # 4. Scrollable Container for Achievement Cards
        # -------------------------------------------------------------
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        
        self.cards_container = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(8)
        self.cards_layout.addStretch()

        self.scroll_area.setWidget(self.cards_container)
        main_layout.addWidget(self.scroll_area, 1)

        # -------------------------------------------------------------
        # 5. Footer Dialog Buttons
        # -------------------------------------------------------------
        footer_layout = QHBoxLayout()
        footer_layout.setContentsMargins(0, 0, 0, 0)

        self.stats_footer_lbl = QLabel("")
        self.stats_footer_lbl.setStyleSheet("color: #71717A; font-size: 11px;")
        footer_layout.addWidget(self.stats_footer_lbl)
        footer_layout.addStretch()

        btn_close = QPushButton("Done")
        btn_close.setFixedHeight(34)
        btn_close.setStyleSheet("""
            QPushButton {
                background-color: #3B9FE8;
                border: none;
                border-radius: 8px;
                padding: 0 24px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton:hover {
                background-color: #55ACED;
            }
            QPushButton:pressed {
                background-color: #2789D0;
            }
        """)
        btn_close.clicked.connect(self.accept)
        footer_layout.addWidget(btn_close)

        main_layout.addLayout(footer_layout)

    def _create_segment_button(self, text: str, is_checked: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setCheckable(True)
        btn.setChecked(is_checked)
        btn.setFixedHeight(28)
        btn.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: #A1A1AA;
                border: none;
                border-radius: 7px;
                padding: 0 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                color: #FFFFFF;
            }
            QPushButton:checked {
                background-color: rgba(255, 255, 255, 0.12);
                color: #FFFFFF;
                font-weight: 700;
            }
        """)
        return btn

    def _load_and_sync_achievements(self, force: bool = False):
        """Render cached achievements, then resolve local/Steam state once."""
        if self.fetch_worker is not None and self.fetch_worker.isRunning():
            return
        if self._schema_binding is not None:
            if not force:
                return
            self._close_managed_schema_binding()
        app_id = self.game_steam_id.strip() if self.game_steam_id else ""
        if not app_id:
            self.status_tag.setText(" No Steam AppID ")
            self.status_tag.setStyleSheet("background: rgba(255, 69, 58, 0.15); color: #FF453A; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
            self._render_cards()
            return

        if force:
            if self.achievement_resource_service is not None:
                self.achievement_resource_service.invalidate(
                    AchievementTarget(
                        int(self.game_id),
                        app_id,
                        str(self.game_path or ""),
                        str(self.game_proton_path or ""),
                    )
                )
            else:
                from core.achievement_coordinator import invalidate
                invalidate(app_id, self.game_path, self.game_proton_path)

        # Show the last known schema immediately, but always let the shared
        # resolver reconcile it with local state and authenticated Steam.
        db_achs = self._read_game_achievements()
        if db_achs:
            self.achievements = db_achs
            self.status_tag.setText(" Cached · offline ")
            self.status_tag.setStyleSheet("background: rgba(10, 132, 255, 0.15); color: #3B9FE8; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
            self._render_cards()

        from core.network_policy import automatic_network_allowed
        if not automatic_network_allowed():
            self.status_tag.setText(" Cached · offline mode ")
            self.status_tag.setStyleSheet("background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
            self._render_cards()
            return

        self.status_tag.setText(" Resolving achievement data… ")
        self.status_tag.setStyleSheet("background: rgba(10, 132, 255, 0.15); color: #3B9FE8; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")

        if self.request_manager is not None:
            target = AchievementTarget(
                int(self.game_id),
                app_id,
                str(self.game_path or ""),
                str(self.game_proton_path or ""),
            )
            spec = self.achievement_resource_service.status_spec(
                target,
                db_path=(
                    self.library_service.database_path
                    if self.library_service is not None
                    else getattr(self.db, "db_path", None)
                ),
                priority=RequestPriority.NORMAL,
                tag="achievement_dialog",
                download_icons=True,
            )

            try:
                handle = self.request_manager.submit(spec)
                self._schema_request_key = handle.key
                self._schema_binding = bind_request(
                    self.request_manager,
                    handle,
                    self._on_managed_resolution_state,
                    parent=self,
                    # A dialog closing must not cancel a request another
                    # dialog may be sharing. The binding still detaches.
                    cancel_on_close=False,
                )
            except Exception as exc:
                self._close_managed_schema_binding()
                self._on_schema_failed(self.game_id, app_id, str(exc))
            return

        self.fetch_worker = SteamAchievementFetcherWorker(
            self.game_id,
            app_id,
            game_path=self.game_path,
            proton_path=self.game_proton_path,
            download_icons=True,
            parent=self,
            request_manager=self.request_manager,
        )
        self.fetch_worker.resolution_ready.connect(self._on_resolution_ready)
        self.fetch_worker.failed.connect(self._on_schema_failed)
        worker = self.fetch_worker
        worker.finished.connect(lambda w=worker: self._release_fetch_worker(w))
        worker.finished.connect(worker.deleteLater)
        self.fetch_worker.start()

    def _on_managed_resolution_state(self, result: ResourceResult) -> None:
        """Apply manager results on the dialog's Qt thread."""
        if self._close_requested or result.key != self._schema_request_key:
            return
        if result.status == ResourceStatus.LOADING:
            self.status_tag.setText(" Resolving achievement data… ")
            return
        if result.status in {ResourceStatus.READY, ResourceStatus.STALE} and result.value is not None:
            value = result.value
            resolution = value[0] if isinstance(value, tuple) else value
            self._on_resolution_ready(self.game_id, self.game_steam_id, resolution)
            return
        if result.status in {
            ResourceStatus.ERROR,
            ResourceStatus.OFFLINE,
            ResourceStatus.UNAVAILABLE,
            ResourceStatus.AUTHENTICATION_REQUIRED,
            ResourceStatus.PERMISSION_DENIED,
            ResourceStatus.CONFLICT,
        }:
            self._on_schema_failed(
                self.game_id,
                self.game_steam_id,
                str(result.error or "Achievement data unavailable"),
            )

    def _close_managed_schema_binding(self) -> None:
        binding = self._schema_binding
        self._schema_binding = None
        self._schema_request_key = None
        if binding is not None:
            binding.close()

    def _close_icon_bindings(self) -> None:
        bindings, self._icon_bindings = self._icon_bindings, []
        self._icon_items_by_key.clear()
        for binding in bindings:
            binding.close()

    def _watch_achievement_icons(self, schema: list[dict]) -> None:
        """Queue missing badge downloads and apply each result on the UI thread."""
        if self.request_manager is None or not schema or not self.game_steam_id:
            return
        self._close_icon_bindings()
        from core.achievement_schema import download_achievement_icons_batch

        # Always submit this idempotent batch here. A shared status request may
        # have been deduplicated against a caller that did not request icons.
        download_achievement_icons_batch(
            schema, self.game_steam_id, request_manager=self.request_manager
        )
        for achievement in schema:
            if not (achievement.get("icon_url") or achievement.get("icongray_url")):
                continue
            key = RequestKey(
                "achievement-icons",
                f"{self.game_steam_id}:{achievement.get('api_name', 'ACH')}",
                "v1",
            )
            self._icon_items_by_key[key] = achievement
            binding = ResourceBinding(self.request_manager, key, parent=self)
            binding.state_changed.connect(self._on_achievement_icon_state)
            self._icon_bindings.append(binding)

    def _on_achievement_icon_state(self, result: ResourceResult) -> None:
        if self._close_requested or result.status not in {ResourceStatus.READY, ResourceStatus.STALE}:
            return
        achievement = self._icon_items_by_key.get(result.key)
        if achievement is None or not isinstance(result.value, dict):
            return
        paths = {
            field: path for field, path in result.value.items()
            if field in {"icon_path", "icongray_path"}
            and isinstance(path, str) and os.path.isfile(path)
        }
        if not paths:
            return
        achievement.update(paths)
        card = self._achievement_cards.get(str(achievement.get("api_name", "")))
        if card is not None:
            card.set_icon_paths(paths)

    def _read_game_achievements(self) -> list[dict]:
        if self.library_service is not None:
            return self.library_service.game_achievements(self.game_id)
        return self.db.get_game_achievements(self.game_id)

    def _release_fetch_worker(self, worker) -> None:
        """Release completed resolver workers so refreshes do not accumulate children."""
        if self.fetch_worker is worker:
            self.fetch_worker = None

    def _on_resolution_ready(self, game_id: int, app_id: str, resolution):
        if game_id != self.game_id or self._close_requested:
            return
        self._last_resolution = resolution
        self._watch_achievement_icons(getattr(resolution, "schema", []) or [])
        if self.library_service is not None:
            self.library_service.persist_achievement_resolution(game_id, app_id, resolution)
        else:
            from core.achievement_persistence import persist_resolution
            persist_resolution(self.db, game_id, app_id, resolution)
        self.achievements = self._read_game_achievements()

        self._set_resolution_status(resolution)
        self._render_cards()

    def _on_schema_fetched(self, game_id: int, app_id: str, achs_list: list):
        if game_id == self.game_id:
            if self.library_service is not None:
                self.library_service.save_achievement_schema(game_id, app_id, achs_list)
            else:
                self.db.save_achievement_schema(game_id, app_id, achs_list)
            self.achievements = self._read_game_achievements()
            self.status_tag.setText(" Definitions cached ")
            self.status_tag.setStyleSheet("background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
            self._render_cards()

    def _on_schema_failed(self, game_id: int, app_id: str, error: str):
        if game_id == self.game_id:
            # Missing schema is not an empty achievement list.  Keep any
            # already cached cards visible and explain the unavailable source.
            if self._last_resolution is not None:
                self._set_resolution_status(self._last_resolution)
                detail = str(error or "Achievement definitions could not be loaded.").strip()
                prior = self.status_tag.toolTip().strip()
                self.status_tag.setToolTip("\n".join(part for part in (prior, detail) if part))
            else:
                detail = str(error or "No supported achievement definition source is available.").strip()
                self.status_tag.setText(" Definitions unavailable ")
                self.status_tag.setStyleSheet("background: rgba(142, 142, 147, 0.15); color: #AEAEB2; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 6px;")
                self.status_tag.setToolTip(detail)
            self._render_cards()

    def _on_search_changed(self, text: str):
        self.search_query = text.strip().lower()
        self._render_cards()

    def _on_filter_changed(self, button_id: int):
        if button_id == 1:
            self.current_filter = "unlocked"
        elif button_id == 2:
            self.current_filter = "locked"
        elif button_id == 3:
            self.current_filter = "secret"
        else:
            self.current_filter = "all"
        self._render_cards()

    def _on_sort_changed(self, index: int):
        self.sort_mode = self.combo_sort.currentData() or "default"
        self._render_cards()

    def _render_cards(self):
        # Clear existing cards
        while self.cards_layout.count() > 1:
            item = self.cards_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        unlocked_count = sum(1 for a in self.achievements if a.get("unlocked"))
        total_count = len(self.achievements)
        locked_count = total_count - unlocked_count
        secret_count = sum(1 for a in self.achievements if a.get("hidden"))
        pct = round((unlocked_count / total_count) * 100.0, 1) if total_count > 0 else 0.0

        # Update Metric Counter Cards
        self.card_unlocked.update_values(str(unlocked_count), f"{unlocked_count} of {total_count} Badges")
        self.card_progress.update_values(f"{int(pct)}%", f"{pct}% Completed")
        self.card_locked.update_values(str(locked_count), f"{locked_count} Remaining")
        self.progress_bar.setValue(int(pct))

        # Update Segment Tabs Labels with Counts
        self.btn_tab_all.setText(f"All ({total_count})")
        self.btn_tab_unlocked.setText(f"Unlocked ({unlocked_count})")
        self.btn_tab_locked.setText(f"Locked ({locked_count})")
        self.btn_tab_secret.setText(f"Secret ({secret_count})")

        filtered = []
        for a in self.achievements:
            unlocked = bool(a.get("unlocked", False))
            hidden = bool(a.get("hidden", False))

            if self.current_filter == "unlocked" and not unlocked:
                continue
            if self.current_filter == "locked" and unlocked:
                continue
            if self.current_filter == "secret" and not hidden:
                continue

            if self.search_query:
                name_match = self.search_query in a.get("display_name", "").lower()
                desc_match = self.search_query in a.get("description", "").lower()
                api_match = self.search_query in a.get("api_name", "").lower()
                if not (name_match or desc_match or api_match):
                    continue

            filtered.append(a)

        # Sort
        if self.sort_mode == "unlocked_first":
            filtered.sort(key=lambda x: (not x.get("unlocked", False), -float(x.get("unlock_time", 0.0) or 0.0), x.get("display_name", "")))
        elif self.sort_mode == "name_asc":
            filtered.sort(key=lambda x: x.get("display_name", "").lower())

        if not filtered:
            self._achievement_cards = {}
            no_match = QFrame()
            no_match.setStyleSheet("""
                QFrame {
                    background-color: #121214;
                    border: 1px dashed rgba(255, 255, 255, 0.08);
                    border-radius: 12px;
                    padding: 30px;
                }
            """)
            no_layout = QVBoxLayout(no_match)
            no_layout.setSpacing(6)
            
            lbl_msg = QLabel("No Achievements Found")
            lbl_msg.setStyleSheet("color: #FFFFFF; font-size: 14px; font-weight: 700;")
            lbl_msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
            no_layout.addWidget(lbl_msg)

            lbl_sub = QLabel("Try adjusting your filter or search query.")
            lbl_sub.setStyleSheet("color: #A1A1AA; font-size: 12px;")
            lbl_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
            no_layout.addWidget(lbl_sub)

            self.cards_layout.insertWidget(0, no_match)
        else:
            self._achievement_cards = {}
            for ach in filtered:
                card = AppleAchievementCard(ach, self.cards_container)
                self._achievement_cards[str(ach.get("api_name", ""))] = card
                self.cards_layout.insertWidget(self.cards_layout.count() - 1, card)

        self.stats_footer_lbl.setText(f"Showing {len(filtered)} of {total_count} achievements")
