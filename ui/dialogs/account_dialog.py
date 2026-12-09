"""
Advanced cloud storage and device management dialog.

Opened from Cloud Center. It shows the signed-in identity, quota, registered
devices, and per-game cloud save versions hosted on the configured backend.
Network work happens on daemon threads; results marshal back via signals.
"""

import time

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QWidget, QLabel, QPushButton,
    QProgressBar, QListWidget, QListWidgetItem, QMessageBox, QSplitter,
    QComboBox, QToolButton,
)

from ui.components.sidebar import add_soft_shadow
from ui.components.popup_shell import PopupDialog
from ui.components.save_history_timeline import SaveHistoryTimeline
from ui.components.cloud_ui import (
    CloudStatusPanel,
    confirm_delete,
    confirm_restore,
    set_accessible_status,
    set_cloud_focus_order,
    set_cloud_initial_focus,
)
from core.logger import get_logger
from core.safe_thread import TaskSupervisor
from core.cloud_account_service import CloudAccountService, CloudAccountSnapshot
from core.cloud_operation_service import CloudOperationService, CloudOperationTarget
from core.request_contracts import RequestPriority, ResourceStatus
from core.date_formatting import format_datetime_timestamp
from ui.resource_binding import ResourceBinding, bind_request

logger = get_logger("AccountDialog")

try:
    from ui.dialogs.save_conflict_dialog import format_bytes
except ImportError:  # pragma: no cover - standalone safety
    def format_bytes(size_bytes: int) -> str:
        size = float(size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024:
                return f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} TB"


def _relative_time(ts: float) -> str:
    if ts <= 0:
        return "never"
    delta = max(0.0, time.time() - ts)
    if delta < 60:
        return "just now"
    if delta < 3600:
        mins = int(delta // 60)
        return f"{mins} min{'s' if mins != 1 else ''} ago"
    if delta < 86400:
        hrs = int(delta // 3600)
        return f"{hrs} hr{'s' if hrs != 1 else ''} ago"
    if delta < 604800:
        days = int(delta // 86400)
        return f"{days} day{'s' if days != 1 else ''} ago"
    weeks = max(1, int(delta // 604800))
    return f"{weeks} week{'s' if weeks != 1 else ''} ago"


class AccountDialog(PopupDialog):
    """Frameless profile manager for SafeLauncher cloud saves."""

    _data_ready = pyqtSignal(object)   # {'ok': {...}} | {'error': str}
    _op_done = pyqtSignal(object)

    def __init__(
        self,
        parent=None,
        request_manager=None,
        *,
        cloud_account_service=None,
        cloud_operation_service=None,
        initial_game_name: str = "",
        initial_game_id: int | None = None,
    ):
        super().__init__("Cloud Storage & Devices", parent)
        self.setMinimumSize(700, 500)
        self.resize(860, 620)
        self.setSizeGripEnabled(True)
        self._games = []
        self._quota = {}
        self._busy = False
        self._initial_game_name = str(initial_game_name or "").strip()
        self._initial_game_id = initial_game_id
        self._task_supervisor = TaskSupervisor(self, logger)
        self.request_manager = request_manager
        self.cloud_account_service = cloud_account_service or CloudAccountService()
        self.cloud_operation_service = cloud_operation_service or (
            CloudOperationService(request_manager) if request_manager is not None else None
        )
        self._resource_bindings: dict[str, ResourceBinding] = {}

        body_layout = self.popup_layout(margins=(20, 16, 20, 16), spacing=12)

        # --- identity header -------------------------------------------------
        header_row = QHBoxLayout()
        self.lbl_avatar = QLabel("?")
        self.lbl_avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_avatar.setFixedSize(44, 44)
        set_accessible_status(
            self.lbl_avatar,
            "Cloud account avatar",
            "Initials placeholder for the connected private cloud account.",
        )
        self._style_avatar("?", ok=False)
        header_row.addWidget(self.lbl_avatar)

        ident_col = QVBoxLayout()
        ident_col.setSpacing(2)
        self.lbl_email = QLabel("Not signed in")
        self.lbl_email.setFont(QFont("Arial", 13, QFont.Weight.Bold))
        self.lbl_email.setStyleSheet("color: #F4F4F5;")
        set_accessible_status(self.lbl_email, "Cloud account identity")
        ident_col.addWidget(self.lbl_email)
        self.lbl_subject = QLabel("")
        self.lbl_subject.setStyleSheet("color: #71717A; font-size: 11px;")
        set_accessible_status(self.lbl_subject, "Cloud account details")
        ident_col.addWidget(self.lbl_subject)
        header_row.addLayout(ident_col)
        header_row.addStretch()

        self.combo_backend = QComboBox()
        self.combo_backend.addItem("Backend: Local folder sync", "local")
        self.combo_backend.addItem("Backend: Convex account", "convex")
        self.combo_backend.setCurrentIndex(1 if self.cloud_account_service.mode() == "convex" else 0)
        self.combo_backend.currentIndexChanged.connect(self._on_backend_changed)
        self.combo_backend.setMinimumWidth(220)
        self.combo_backend.setAccessibleName("Cloud backend")
        header_row.addWidget(self.combo_backend)
        body_layout.addLayout(header_row)

        self.btn_account_details = QToolButton()
        self.btn_account_details.setText("Technical details")
        self.btn_account_details.setCheckable(True)
        self.btn_account_details.setArrowType(Qt.ArrowType.RightArrow)
        self.btn_account_details.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_account_details.setStyleSheet(
            "QToolButton { color: #A1A1AA; background: transparent; border: none; "
            "padding: 2px 0; font-size: 11px; font-weight: 600; text-align: left; }"
            "QToolButton:hover { color: #F4F4F5; }"
        )
        self.btn_account_details.setAccessibleName("Show cloud account technical details")
        body_layout.addWidget(self.btn_account_details)
        self.lbl_endpoint_details = QLabel("Endpoint: --")
        self.lbl_endpoint_details.setStyleSheet("color: #71717A; font-size: 10px; font-family: monospace;")
        self.lbl_endpoint_details.setWordWrap(True)
        self.lbl_endpoint_details.setVisible(False)
        set_accessible_status(self.lbl_endpoint_details, "Cloud account endpoint")
        body_layout.addWidget(self.lbl_endpoint_details)

        def _toggle_account_details(checked: bool) -> None:
            self.btn_account_details.setArrowType(
                Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow
            )
            self.lbl_endpoint_details.setVisible(bool(checked))

        self.btn_account_details.toggled.connect(_toggle_account_details)

        self.cloud_status_panel = CloudStatusPanel(self, compact=True, show_action=False)
        body_layout.addWidget(self.cloud_status_panel)

        # --- quota bar --------------------------------------------------------
        quota_box = QWidget()
        quota_layout = QVBoxLayout(quota_box)
        quota_layout.setContentsMargins(0, 0, 0, 0)
        quota_layout.setSpacing(4)
        self.bar_quota = QProgressBar()
        self.bar_quota.setFixedHeight(14)
        self.bar_quota.setTextVisible(False)
        self.bar_quota.setRange(0, 1000)
        self.bar_quota.setValue(0)
        self.bar_quota.setStyleSheet("""
            QProgressBar {
                background: #18181B;
                border: 1px solid #202024;
                border-radius: 7px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #3B9FE8, stop:1 #7C5CFF);
                border-radius: 6px;
            }
        """)
        quota_layout.addWidget(self.bar_quota)
        self.lbl_quota_text = QLabel("Connect an account to see cloud usage.")
        self.lbl_quota_text.setStyleSheet("color: #A1A1AA; font-size: 11px;")
        set_accessible_status(self.lbl_quota_text, "Cloud storage usage")
        quota_layout.addWidget(self.lbl_quota_text)
        body_layout.addWidget(quota_box)

        # --- devices -----------------------------------------------------------
        devices_row = QHBoxLayout()
        devices_row.setSpacing(8)
        lbl_devices = QLabel("Devices")
        lbl_devices.setFont(QFont("Arial", 10, QFont.Weight.Bold))
        lbl_devices.setStyleSheet("color: #FFFFFF;")
        devices_row.addWidget(lbl_devices)

        self.lst_devices = QListWidget()
        self.lst_devices.setMaximumHeight(86)
        self.lst_devices.setStyleSheet(
            "QListWidget { background:#121214; border:1px solid #202024; border-radius:6px; color:#E5E7EB; }"
            "QListWidget::item { padding:5px; }"
            "QListWidget::item:selected { background:#3B9FE8; color:white; }"
        )
        devices_row.addWidget(self.lst_devices, 1)

        self.btn_revoke_device = QPushButton("Revoke Selected")
        self.btn_revoke_device.setStyleSheet(
            "QPushButton { background:#202024; color:#F05D6C; border:1px solid #2A2A2E;"
            "border-radius:5px; padding:6px 12px; }"
            "QPushButton:hover { border-color:#F05D6C; }"
        )
        self.btn_revoke_device.clicked.connect(self._revoke_selected_device)
        self.btn_revoke_device.setAccessibleName("Revoke selected device")
        self.btn_revoke_device.hide()
        devices_row.addWidget(self.btn_revoke_device)
        body_layout.addLayout(devices_row)

        # --- games / versions -------------------------------------------------
        self.games_split = QSplitter(Qt.Orientation.Horizontal)
        self.games_split.setChildrenCollapsible(False)

        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)
        lbl_games = QLabel("Games in your cloud")
        lbl_games.setFont(QFont("Arial", 10, QFont.Weight.Bold))
        lbl_games.setStyleSheet("color: #FFFFFF;")
        left_layout.addWidget(lbl_games)
        self.lst_games = QListWidget()
        self.lst_games.currentRowChanged.connect(self._on_game_selected)
        self.lst_games.setStyleSheet(
            "QListWidget { background:#121214; border:1px solid #202024; border-radius:6px; color:#E5E7EB; }"
            "QListWidget::item { padding:7px; }"
            "QListWidget::item:selected { background:#3B9FE8; color:white; }"
        )
        left_layout.addWidget(self.lst_games)
        self.games_split.addWidget(left_panel)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        lbl_versions = QLabel("Cloud save versions by device")
        lbl_versions.setFont(QFont("Arial", 10, QFont.Weight.Bold))
        lbl_versions.setStyleSheet("color: #FFFFFF;")
        right_layout.addWidget(lbl_versions)
        self.history_timeline = SaveHistoryTimeline()
        self.history_timeline.setMinimumHeight(180)
        self.history_timeline.entry_selected.connect(self._on_history_entry_selected)
        ver_btn_row = QHBoxLayout()
        ver_btn_row.setSpacing(6)
        self.btn_restore = QPushButton("Restore selected version")
        self.btn_restore.setStyleSheet(
            "QPushButton { background:#3B9FE8; color:#FFFFFF; border:1px solid #3B9FE8;"
            "border-radius:5px; padding:6px 12px; font-weight:bold; }"
            "QPushButton:hover { background:#3B9FE8; }"
        )
        self.btn_restore.clicked.connect(self._restore_selected_version)
        self.btn_restore.setAccessibleName("Restore selected cloud save version")
        ver_btn_row.addWidget(self.btn_restore)

        self.btn_delete_generation = QPushButton("Delete selected version")
        self.btn_delete_generation.setStyleSheet(
            "QPushButton { background:#202024; color:#F05D6C; border:1px solid #2A2A2E;"
            "border-radius:5px; padding:6px 12px; }"
            "QPushButton:hover { border-color:#F05D6C; }"
        )
        self.btn_delete_generation.clicked.connect(self._delete_selected_version)
        self.btn_delete_generation.setAccessibleName("Delete selected cloud save version")
        ver_btn_row.addWidget(self.btn_delete_generation)
        right_layout.addWidget(self.history_timeline, 1)
        right_layout.addLayout(ver_btn_row)
        self.games_split.addWidget(right_panel)
        self.games_split.setStretchFactor(0, 3)
        self.games_split.setStretchFactor(1, 2)
        body_layout.addWidget(self.games_split, 1)

        # --- footer actions ----------------------------------------------------
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.reload)
        self.btn_refresh.setAccessibleName("Refresh cloud account data")
        footer.addWidget(self.btn_refresh)
        self.btn_auth_toggle = QPushButton("Sign In…")
        self.btn_auth_toggle.clicked.connect(self._auth_action)
        self.btn_auth_toggle.setAccessibleName("Cloud account connection")
        footer.addWidget(self.btn_auth_toggle)
        footer.addStretch()

        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_close.setDefault(True)
        btn_close.setAccessibleName("Close cloud storage manager")
        footer.addWidget(btn_close)
        body_layout.addLayout(footer)

        set_cloud_focus_order(
            self,
            self.btn_refresh,
            self.combo_backend,
            self.btn_account_details,
            self.lst_devices,
            self.btn_revoke_device,
            self.lst_games,
            self.history_timeline,
            self.btn_restore,
            self.btn_delete_generation,
            self.btn_auth_toggle,
            btn_close,
        )
        set_cloud_initial_focus(self, self.btn_refresh)

        add_soft_shadow(self)

        self._data_ready.connect(self._apply_data)
        self._op_done.connect(self._apply_op)
        # The manager fetches a fresh listing while open; when it closes,
        # push a status re-check so badges reflect anything new immediately.
        self.finished.connect(self._notify_ancestor_poll)
        self.reload()

    # ------------------------------------------------------------------ #
    # Data loading                                                        #
    # ------------------------------------------------------------------ #

    def _start_task(self, name, work, on_complete):
        registry = getattr(self.parent(), "operation_registry", None)
        operation = None
        if registry is not None:
            operation = registry.start(
                name.replace("SafeLauncher-", "").replace("-", " ").strip(),
                category="Cloud Account",
            )

        def _complete(result):
            if operation is not None:
                registry.finish_result(operation.operation_id, result)
            on_complete(result)

        worker = self._task_supervisor.start(name, work, _complete)
        if operation is not None:
            operation.cancel = getattr(worker, "request_cancel", worker.requestInterruption)
            operation.retry = lambda: self._start_task(name, work, on_complete)
            worker.error_occurred.connect(
                lambda error, op_id=operation.operation_id: registry.fail(op_id, error)
            )
        return worker

    def _deliver_managed_result(self, operation, on_complete, result) -> None:
        try:
            if isinstance(result, Exception):
                result = {"error": str(result)}
        except Exception as error:
            result = {"error": str(error)}
        if hasattr(result, "status"):
            if result.status == ResourceStatus.READY:
                value = result.value
            elif result.status == ResourceStatus.CANCELLED:
                if operation is not None:
                    operation_registry = getattr(self.parent(), "operation_registry", None)
                    if operation_registry is not None:
                        operation_registry.finish(operation.operation_id, state="cancelled")
                return
            else:
                value = {"error": str(result.error or result.status.value)}
        else:
            value = result
        if operation is not None:
            operation_registry = getattr(self.parent(), "operation_registry", None)
            if operation_registry is not None:
                operation_registry.finish_result(operation.operation_id, value)
        on_complete(value)

    def _bind_cloud_operation(self, name, handle, on_complete, transform):
        """Deliver a managed cloud-operation result through the dialog UI bridge."""
        registry = getattr(self.parent(), "operation_registry", None)
        operation = None
        if registry is not None:
            operation = registry.start(
                name.replace("SafeLauncher-", "").replace("-", " ").strip(),
                category="Cloud Account",
            )
            operation.cancel = handle.cancel
        request_id = handle.request_id

        def _deliver(result):
            if result.status in {ResourceStatus.IDLE, ResourceStatus.LOADING}:
                return
            if result.status == ResourceStatus.STALE:
                # Show the usable cached account view while the manager keeps
                # the binding alive for its fresh response.
                on_complete(transform(result.value))
                return
            binding = self._resource_bindings.pop(request_id, None)
            if binding is not None:
                binding.close()
            if result.status == ResourceStatus.CANCELLED:
                if operation is not None:
                    registry.finish(operation.operation_id, state="cancelled")
                return
            if result.status == ResourceStatus.READY:
                value = transform(result.value)
            else:
                value = {"error": str(result.error or result.status.value)}
            if operation is not None:
                registry.finish_result(operation.operation_id, value)
            on_complete(value)

        self._resource_bindings[request_id] = bind_request(
            self.request_manager,
            handle,
            _deliver,
            self,
            cancel_on_close=True,
        )
        return handle

    def closeEvent(self, event):
        if self.request_manager is not None:
            for binding in tuple(self._resource_bindings.values()):
                binding.close()
            self._resource_bindings.clear()
        self._task_supervisor.cancel_all(100)
        if self._task_supervisor.has_running_tasks():
            QTimer.singleShot(100, self.close)
            event.ignore()
            return
        super().closeEvent(event)

    def reload(self):
        if self._busy:
            return
        self._busy = True
        self.cloud_status_panel.set_loading("Loading account, device, and cloud-save data…", action_text="")
        self.lbl_quota_text.setText("Loading…")
        self._start_task("SafeLauncher-AccountLoad", self._load_worker, self._data_ready.emit)

    def _load_worker(self):
        try:
            from core.cloud_backend import get_site_url
            from core.network_policy import is_offline_mode, automatic_network_allowed
            from core.request_contracts import is_network_offline_error

            if is_offline_mode() or not automatic_network_allowed():
                if self.request_manager is not None:
                    context = self.cloud_account_service.current_context()
                    state = self.request_manager.state(self.cloud_account_service.snapshot_key(context))
                    if state.usable and state.value:
                        snapshot = CloudAccountSnapshot.from_payload(state.value)
                        return {
                            "ok": {
                                "email": snapshot.overview.get("email") or "SafeLauncher Cloud",
                                "listing": snapshot.listing,
                                "overview": snapshot.overview,
                            },
                            "stale": True,
                            "offline": True,
                        }
                return {
                    "error": "Offline mode enabled.",
                    "offline": True,
                }

            site = get_site_url()
            if not site:
                return {"ok": None}   # not connected state

            snapshot = None
            is_stale = False
            is_offline = False

            if (
                self.request_manager is not None
                and self.cloud_account_service.request_manager is not None
            ):
                try:
                    handle = self.cloud_account_service.request_snapshot(
                        priority=RequestPriority.CRITICAL,
                        tag="account_dialog",
                    )
                    result = handle.future.result(timeout=10)
                    if not result.usable:
                        state = self.request_manager.state(handle.key)
                        if state.usable:
                            result = state
                    if result.usable:
                        snapshot = CloudAccountSnapshot.from_payload(result.value)
                        is_stale = result.status == ResourceStatus.STALE
                    elif result.status == ResourceStatus.OFFLINE or is_network_offline_error(result.error):
                        is_offline = True
                except Exception as exc:
                    if is_network_offline_error(exc):
                        is_offline = True
                    else:
                        logger.debug("Managed account snapshot error: %s; falling back to direct snapshot", exc)

            if snapshot is None and not is_offline:
                try:
                    snapshot = self.cloud_account_service.snapshot()
                    is_stale = False
                except Exception as direct_exc:
                    if is_network_offline_error(direct_exc):
                        is_offline = True
                    else:
                        raise direct_exc

            if is_offline and snapshot is None:
                if self.request_manager is not None:
                    context = self.cloud_account_service.current_context()
                    state = self.request_manager.state(self.cloud_account_service.snapshot_key(context))
                    if state.usable and state.value:
                        snapshot = CloudAccountSnapshot.from_payload(state.value)
                        return {
                            "ok": {
                                "email": snapshot.overview.get("email") or "SafeLauncher Cloud",
                                "listing": snapshot.listing,
                                "overview": snapshot.overview,
                            },
                            "stale": True,
                            "offline": True,
                        }
                return {
                    "error": "No internet connection detected.",
                    "offline": True,
                }

            return {
                "ok": {
                    "email": snapshot.overview.get("email") or "SafeLauncher Cloud",
                    "listing": snapshot.listing,
                    "overview": snapshot.overview,
                },
                "stale": is_stale,
                "offline": is_offline,
            }
        except Exception as e:
            from core.request_contracts import is_network_offline_error
            from core.cloud_backend import describe_cloud_error
            if is_network_offline_error(e):
                logger.debug("Account data load skipped (offline): %s", e)
                return {
                    "error": "No internet connection detected.",
                    "offline": True,
                }
            logger.warning(f"Account data load failed: {e}")
            return {
                "error": describe_cloud_error(e),
                "status": getattr(e, "status_code", 0) or getattr(e, "status", 0),
            }

    def _apply_data(self, payload: dict):
        self._busy = False
        if "error" in payload:
            if payload.get("offline"):
                self.lbl_email.setText("Offline")
                self.lbl_subject.setText("No internet connection · offline mode")
                self.lbl_quota_text.setText(str(payload["error"]))
                self.cloud_status_panel.set_offline(str(payload["error"]), action_text="")
            else:
                is_missing_endpoint = payload.get("status") == 404
                self.lbl_email.setText("Backend endpoint missing" if is_missing_endpoint else "Cloud unreachable")
                self.lbl_subject.setText(
                    "The backend answered, but its SafeLauncher API is not deployed."
                    if is_missing_endpoint else "Check the endpoint and Secret Access Key."
                )
                self.lbl_quota_text.setText(payload["error"])
                self.cloud_status_panel.set_error(
                    str(payload["error"]),
                    title="Cloud account unavailable",
                    action_text="",
                )
            self.btn_auth_toggle.setText("Retry")
            self._populate_devices([])
            self._populate_games([])
            return

        snapshot = payload.get("ok")
        if snapshot is None:
            self._render_signed_out()
            return

        overview = snapshot["overview"]
        listing = snapshot["listing"]
        self._quota = {"used": listing.get("bytesUsed", 0),
                       "total": listing.get("quotaBytes", 1)}
        from core.cloud_backend import get_site_url
        site = get_site_url()
        concurrent = overview.get("concurrentDevices", 1)
        is_stale = bool(payload.get("stale"))
        is_offline = bool(payload.get("offline"))
        if is_offline:
            self.lbl_email.setText("Private Cloud Connected · offline")
            self.cloud_status_panel.set_offline("Showing cached account data while offline.", action_text="")
        elif is_stale:
            self.lbl_email.setText("Private Cloud Connected · using cached data")
            self.cloud_status_panel.set_ready(
                "Showing cached account data; refresh pending.",
                stale=True,
                action_text="",
            )
        else:
            self.lbl_email.setText("Private Cloud Connected")
            self.cloud_status_panel.set_ready("Account and cloud storage data is current.", action_text="")
        subject_parts = []
        if concurrent:
            subject_parts.append(f"{concurrent} device(s) online")
        subject_parts.append("Server-enforced quota")
        if is_stale:
            subject_parts.append("refresh pending")
        self.lbl_subject.setText(" · ".join(subject_parts))
        self.lbl_endpoint_details.setText(f"Endpoint: {site}")
        self._style_avatar("C", ok=True)

        used_bytes = self._quota["used"]
        total_bytes = self._quota["total"]
        pct = min(1.0, used_bytes / max(1, total_bytes))
        self.bar_quota.setValue(int(pct * 1000))
        chunk_color = "#3B9FE8" if pct < 0.75 else ("#E5A93D" if pct < 0.92 else "#F05D6C")
        quota_style = self.bar_quota.styleSheet()
        for old_color in ("#3B9FE8", "#E5A93D", "#F05D6C", "#E5A93D"):
            quota_style = quota_style.replace(f"stop:0 {old_color}", f"stop:0 {chunk_color}")
        self.bar_quota.setStyleSheet(quota_style)
        free = total_bytes - used_bytes
        self.lbl_quota_text.setStyleSheet(
            f"color: {'#E5A93D' if pct >= 0.92 else '#A1A1AA'}; font-size: 11px;"
        )
        self.lbl_quota_text.setText(
            f"{format_bytes(used_bytes)} of {format_bytes(total_bytes)} "
            f"used ({format_bytes(max(0, free))} free) · max {format_bytes(overview.get('maxSaveBytes', 0))} per save · "
            f"keeping the last {overview.get('keepVersions', '?')} versions"
        )

        self.btn_auth_toggle.setText("Disconnect")
        self._populate_devices(overview.get("devices", []))
        self._populate_games(listing.get("games", []))

    def _populate_devices(self, devices):
        """Fill the device list and expose revocation for remote entries."""
        self._devices = devices or []
        self.history_timeline.set_devices(self._devices)
        self.lst_devices.clear()
        if not self._devices:
            item = QListWidgetItem("No registered devices.")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.lst_devices.addItem(item)
            self.btn_revoke_device.hide()
            return
        for d in self._devices:
            seen = format_datetime_timestamp(d.get("lastSeenAt", 0) / 1000, "%H:%M")
            state = "online" if d.get("isOnline") else "offline"
            item = QListWidgetItem(
                f"{d.get('deviceName', 'Device')} ({d.get('platform', '?')}) · "
                f"{state} · last seen {seen}"
            )
            item.setData(Qt.ItemDataRole.UserRole, d.get("deviceId", ""))
            self.lst_devices.addItem(item)
        self.btn_revoke_device.show()

    def _revoke_selected_device(self):
        row = self.lst_devices.currentRow()
        if row < 0 or row >= len(self._devices):
            return
        device = self._devices[row]
        device_id = device.get("deviceId", "")
        if not device_id:
            return
        answer = QMessageBox.question(
            self, "Revoke Device",
            f"Revoke '{device.get('deviceName', device_id)}'?\n\nIt will be removed from the device "
            "list and its heartbeats will no longer register it. (Note: all devices share this "
            "deployment's Secret Key; rotating the key is required to block access completely.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.btn_revoke_device.setEnabled(False)

        if self.request_manager is not None and self.cloud_account_service.request_manager is not None:
            handle = self.cloud_account_service.request_revoke_device(
                device_id,
                priority=RequestPriority.NORMAL,
                tag="account_device_revoke",
            )
            self._bind_cloud_operation(
                "SafeLauncher-DeviceRevoke",
                handle,
                self._op_done.emit,
                lambda revoked: {"revoked": device_id} if revoked else {
                    "error": "The device could not be revoked.",
                },
            )
            return
        self._op_done.emit({
            "error": "Cloud service is not available in this view.",
            "guidance": "Open Cloud Center from the main SafeLauncher window and try again.",
        })

    def _render_signed_out(self):
        self.cloud_status_panel.set_empty(
            "Connect a cloud account to manage devices and save versions.",
            action_text="",
        )
        self.lbl_email.setText("Not connected")
        self.lbl_subject.setText("Convex backend not configured")
        self.btn_account_details.setChecked(False)
        self.lbl_endpoint_details.setText("Endpoint: Not configured")
        self._style_avatar("?", ok=False)
        self.bar_quota.setValue(0)
        self.lbl_quota_text.setText(
            "Configure your private Convex cloud in Settings → Cloud or via "
            "'safelauncher --setup-cloud' to store encrypted saves."
        )
        self.btn_auth_toggle.setText("Setup Wizard…")
        self._populate_devices([])
        self._populate_games([])

    def _populate_games(self, games):
        self._games = list(games or [])
        self.lst_games.clear()
        self.history_timeline.set_message("Select a game to see its cloud save versions.")
        self.btn_restore.setEnabled(False)
        self.btn_delete_generation.setEnabled(False)

        initial_key = ""
        if self._initial_game_name:
            from core.cloud_save_sync import resolve_name_key
            initial_norm = self._initial_game_name.strip()
            initial_key = resolve_name_key(initial_norm)
            already_in_list = any(
                str(g.get("nameKey", "")).lower() == initial_key.lower()
                or str(g.get("displayName", "")).lower() == initial_norm.lower()
                for g in self._games
            )
            if not already_in_list and initial_norm:
                self._games.append({
                    "displayName": initial_norm,
                    "nameKey": initial_key,
                    "versions": [],
                    "totalBytes": 0,
                    "latestSourceMtime": int(time.time()),
                })

        if not self._games:
            item = QListWidgetItem("No saves uploaded yet.")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self.lst_games.addItem(item)
            return

        sorted_games = sorted(self._games, key=lambda x: x.get("latestSourceMtime", 0), reverse=True)
        target_row = -1
        for idx, g in enumerate(sorted_games):
            count = len(g.get("versions", []))
            size_txt = format_bytes(g.get("totalBytes", 0))
            display_name = str(g.get("displayName") or "Unnamed game")
            item = QListWidgetItem(
                f"{display_name}\n"
                f"{count} version(s) · {size_txt} · updated {_relative_time(g.get('latestSourceMtime', 0))}"
            )
            item.setData(Qt.ItemDataRole.UserRole, g.get("nameKey"))
            self.lst_games.addItem(item)
            if self._initial_game_name and (
                (initial_key and str(g.get("nameKey", "")).lower() == initial_key.lower())
                or str(g.get("displayName", "")).lower() == self._initial_game_name.strip().lower()
            ):
                target_row = idx

        if target_row >= 0:
            self.lst_games.setCurrentRow(target_row)

    # ------------------------------------------------------------------ #
    # Interactions                                                        #
    # ------------------------------------------------------------------ #

    def _on_game_selected(self, row: int):
        self.btn_restore.setEnabled(False)
        self.btn_delete_generation.setEnabled(False)
        if row < 0 or row >= len(self._games):
            self.history_timeline.set_message("Select a game to see its cloud save versions.")
            return
        game = sorted(self._games, key=lambda x: x.get("latestSourceMtime", 0), reverse=True)[row]
        entries = []
        for version in game.get("versions", []):
            if not isinstance(version, dict):
                continue
            entry = dict(version)
            entry.update({
                "source": "cloud",
                "display_name": f"Cloud save version {entry.get('version', '?')}",
                "size_bytes": entry.get("sizeBytes", 0),
                "created_at": entry.get("createdAt", 0),
                "uploaded_at": entry.get("uploadedAt", 0),
            })
            entries.append(entry)
        if not entries:
            self.history_timeline.set_message(
                f"No cloud save versions uploaded yet for {game.get('displayName', 'this game')}."
            )
            return
        self.history_timeline.set_entries(entries)
        has_entries = bool(self.history_timeline.entries())
        self.btn_restore.setEnabled(has_entries)
        self.btn_delete_generation.setEnabled(has_entries)

    def _on_history_entry_selected(self, _entry=None):
        enabled = self.history_timeline.selected_entry() is not None
        self.btn_restore.setEnabled(enabled)
        self.btn_delete_generation.setEnabled(enabled)

    def _restore_selected_version(self):
        game_item = self.lst_games.currentItem()
        selected = self.history_timeline.selected_entry()
        if not game_item or selected is None:
            QMessageBox.information(self, "Nothing Selected",
                                    "Pick a game and a stored version first.")
            return
        name_key = game_item.data(Qt.ItemDataRole.UserRole)
        version = selected.raw.get("version")
        if version is None:
            return

        from database import GameDatabase
        db = GameDatabase()
        try:
            all_games = db.get_all_games()
        finally:
            try:
                db.close()
            except Exception:
                logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
        display_name = game_item.text().split("\n")[0].strip()
        matched_game = self.cloud_account_service.match_game_to_library(
            name_key, display_name, all_games
        )


        if not matched_game:
            QMessageBox.warning(
                self, "Game Not Found",
                f"Could not find an installed library game matching '{display_name}'.\n"
                "Please ensure the game is added to your SafeLauncher library."
            )
            return

        confirm = confirm_restore(
            self,
            game_name=matched_game.name,
            entry=selected,
            target_path=matched_game.path,
            title="Restore cloud save version",
        )
        if not confirm:
            return

        if self._busy:
            return
        self._busy = True
        self.lbl_quota_text.setText(f"Restoring cloud save version {version} for '{matched_game.name}'…")

        if self.cloud_operation_service is not None:
            target = CloudOperationTarget(
                matched_game.id,
                matched_game.name,
                matched_game.path,
                matched_game.steam_id or "",
            )
            handle = self.cloud_operation_service.request_restore(
                target,
                target_version=int(version),
                tag="account-history",
            )

            def _restore_result(result):
                if result.success:
                    return {
                        "restored": f"Successfully restored cloud save version {version} for '{matched_game.name}'.",
                        "name": matched_game.name,
                    }
                return {
                    "error": result.error or f"Failed to restore cloud save version {version} for '{matched_game.name}'.",
                    "guidance": result.guidance,
                    "category": result.category,
                }

            self._bind_cloud_operation(
                "SafeLauncher-SaveRestore",
                handle,
                self._op_done.emit,
                _restore_result,
            )
            return

        self._op_done.emit({
            "error": "Cloud service is not available in this view.",
            "guidance": "Open Cloud Center from the main SafeLauncher window and try again.",
        })

    def _delete_selected_version(self):
        game_item = self.lst_games.currentItem()
        selected = self.history_timeline.selected_entry()
        if not game_item or selected is None:
            QMessageBox.information(self, "Nothing selected",
                                    "Pick a game and a stored version first.")
            return
        name_key = game_item.data(Qt.ItemDataRole.UserRole)
        display_name = game_item.text().split("\n")[0].strip()
        version = selected.raw.get("version")
        if version is None:
            QMessageBox.information(self, "Nothing selected", "Select a cloud save version to delete.")
            return
        confirm = confirm_delete(
            self,
            game_name=display_name or "this game",
            version=version,
        )
        if not confirm:
            return
        if self._busy:
            return
        self._busy = True

        if self.request_manager is not None and self.cloud_account_service.request_manager is not None:
            handle = self.cloud_account_service.request_delete_generation(
                name_key,
                int(version),
                priority=RequestPriority.NORMAL,
                tag="account_version_delete",
            )
            self._bind_cloud_operation(
                "SafeLauncher-SaveDelete",
                handle,
                self._op_done.emit,
                lambda deleted: {"deleted": bool(deleted), "name": display_name}
                if deleted else {"error": "The cloud save version could not be deleted."},
            )
            return

        self._op_done.emit({
            "error": "Cloud service is not available in this view.",
            "guidance": "Open Cloud Center from the main SafeLauncher window and try again.",
        })

    def _apply_op(self, payload: dict):
        self._busy = False
        if hasattr(self, "btn_revoke_device"):
            self.btn_revoke_device.setEnabled(True)
        if "error" in payload:
            guidance = payload.get("guidance", "")
            QMessageBox.warning(self, "Operation Failed", f"{payload['error']}\n\n{guidance}".strip())
            self.lbl_quota_text.setText("Operation failed.")
            return
        if "restored_err" in payload:
            QMessageBox.critical(self, "Restore Failed", payload["restored_err"])
            self.lbl_quota_text.setText("Restore failed.")
            return
        if "restored" in payload:
            QMessageBox.information(self, "Restore Completed", payload["restored"])
            self.lbl_quota_text.setText(payload["restored"])
            self.reload()
            return
        if "revoked" in payload:
            self.btn_revoke_device.setEnabled(True)
            self.lbl_quota_text.setText("Device revoked.")
            self.reload()
            return
        name_val = payload.get("name", "game")
        self._show_toast_like(name_val)
        self.reload()

    def _show_toast_like(self, game_name: str):
        self.lbl_quota_text.setText(f"Deleted an older cloud save version for '{game_name}'.")

    def _notify_ancestor_cloud_changed(self):
        """Cloud config just changed here; make the main window drop every
        cached badge/status right away instead of after settings closes."""
        parent = self.parent()
        while parent is not None:
            if hasattr(parent, "_refresh_cloud_after_config_change"):
                parent._refresh_cloud_after_config_change()
                return
            parent = parent.parent()

    def _notify_ancestor_poll(self, *_):
        parent = self.parent()
        while parent is not None:
            if hasattr(parent, "request_cloud_recheck"):
                parent.request_cloud_recheck([], "manager-close")
                return
            parent = parent.parent()

    def _auth_action(self):
        if self.btn_auth_toggle.text().strip().lower() == "retry":
            self.reload()
            return
        from core.cloud_backend import get_site_url
        if get_site_url():
            confirm = QMessageBox.question(
                self, "Disconnect Cloud",
                "Disconnect from this Convex cloud save backend?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm == QMessageBox.StandardButton.Yes:
                self.cloud_account_service.set_mode("local")
                from PyQt6.QtCore import QSettings
                from core.secret_store import delete_secret
                settings = QSettings("SafeLauncher", "SafeLauncher")
                settings.remove("convex_site_url")
                delete_secret("cloud_secret_key")
                delete_secret("convex_deploy_key")
                self.reload()
                self._notify_ancestor_cloud_changed()
        else:
            from ui.dialogs.cloud_wizard_dialog import CloudWizardDialog
            wizard = CloudWizardDialog(self)
            if wizard.exec():
                self.reload()
                self._notify_ancestor_cloud_changed()

    def _on_backend_changed(self, index: int):
        self.cloud_account_service.set_mode(self.combo_backend.itemData(index) or "local")
        self.reload()
        self._notify_ancestor_cloud_changed()

    def _style_avatar(self, text: str, ok: bool):
        self.lbl_avatar.setText(text)
        color = "#3B9FE8" if ok else "#71717A"
        self.lbl_avatar.setStyleSheet(
            "QLabel { background: %s; border-radius: 22px; color: white; "
            "font-size: 18px; font-weight: bold; }" % color
        )
