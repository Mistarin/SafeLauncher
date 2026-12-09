import unittest
from types import SimpleNamespace

from PyQt6.QtWidgets import (
    QApplication, QFormLayout, QLineEdit, QLabel, QToolButton, QFrame, QComboBox,
    QPushButton, QMainWindow, QWidget, QCheckBox,
)
from PyQt6.QtCore import QEvent, QSettings, Qt
from PyQt6.QtGui import QKeyEvent
from unittest.mock import Mock, patch

from core.launch_diagnostics import LaunchDiagnostics
from core.library_controller import LibraryController
from core.library_service import LibraryService
from core.library_state import LibraryStateStore
from database import GameDatabase
from ui.components.popup_shell import PopupDialog
from ui.dialogs.game_dialogs import AddGameDialog, SafeLaunchDialog
from ui.dialogs.settings_dialog import UserSettingsDialog
from ui.components.sidebar import CustomTitleBar
from ui.main_window import MainWindow
from ui.cloud_workflow_controller import CloudWorkflowController
from ui.components.banner_card import GameBannerWidget
from ui.components.virtual_grid import VirtualizedGameGridView, CLOUD_STATUS_ROLE
from ui.components.library_view_host import LibraryViewHost
from ui.components.game_detail_page import GameDetailPageWidget
from core.cloud_models import SyncStatus
from core.cloud_models import SaveStats


class PopupPropertyConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _cloud_controller(self, fixture):
        existing = getattr(fixture, "cloud_workflow_controller", None)
        if existing is not None:
            return existing
        controller = CloudWorkflowController(
            operation_service=getattr(fixture, "cloud_operation_service", Mock()),
            coordinator=getattr(fixture, "cloud_sync_coordinator", Mock()),
            games_provider=lambda: getattr(fixture, "games_by_id", {}),
            running_games=lambda: getattr(fixture, "running_game_ids", set()),
            accepts_work=lambda: not getattr(fixture, "_closing", False),
            network_allowed=getattr(fixture, "_automatic_network_allowed", lambda: True),
            is_closing=lambda: getattr(fixture, "_closing", False),
            set_syncing=getattr(fixture, "_set_cloud_syncing", Mock()),
            update_launch_button=getattr(fixture, "_update_detail_launch_button", Mock()),
            show_toast=getattr(fixture, "_show_toast", Mock()),
            recheck=getattr(fixture, "request_cloud_recheck", Mock()),
        )
        for field in ("_cloud_auto_restore_in_flight", "_cloud_auto_upload_in_flight",
                      "_cloud_auto_restore_attempts", "_cloud_auto_upload_attempts"):
            owned = getattr(controller, field)
            owned.update(getattr(fixture, field, {}))
            setattr(fixture, field, owned)
        fixture.cloud_workflow_controller = controller
        self.addCleanup(controller.dispose)
        return controller

    def test_property_form_aligns_labels_and_expands_fields(self):
        dialog = PopupDialog("Consistency")
        form = QFormLayout()
        value = QLineEdit()
        form.addRow("A long property name:", value)

        dialog.polish_property_form(form)
        label = form.itemAt(0, QFormLayout.ItemRole.LabelRole).widget()

        self.assertEqual(label.objectName(), "propertyLabel")
        self.assertEqual(label.alignment().value, 0x82)  # right + vertical center
        self.assertGreaterEqual(label.minimumWidth(), 160)
        self.assertEqual(value.sizePolicy().horizontalPolicy().name, "Expanding")
        dialog.close()

    def test_info_hint_is_muted_and_accessible(self):
        hint = PopupDialog.info_hint(
            "Credentials stay in the local secret store.",
            tooltip="Credentials are never included in request keys, logs, or caches.",
        )
        icon = hint.findChild(QToolButton, "propertyInfo")
        text = hint.findChild(QLabel, "propertyHintText")

        self.assertIsNotNone(icon)
        self.assertEqual(icon.toolTip(), "Credentials are never included in request keys, logs, or caches.")
        self.assertIsNotNone(text)
        self.assertEqual(text.accessibleDescription(), "Credentials are never included in request keys, logs, or caches.")
        hint.deleteLater()

    def test_settings_uses_shared_section_surfaces_and_contrasting_fields(self):
        with patch("ui.dialogs.settings_dialog.is_desktop_entry_installed", return_value=False):
            dialog = UserSettingsDialog("Player", parent=None)
        try:
            dialog.show()
            self.app.processEvents()
            self.assertGreaterEqual(len(dialog.findChildren(QFrame, "settingsSection")), 5)
            self.assertGreaterEqual(len(dialog.findChildren(QFrame, "settingsDivider")), 5)
            stylesheet = dialog.styleSheet()
            self.assertIn("#18181B", stylesheet)
            self.assertIn("#1C1C1F", stylesheet)
            self.assertIn("QLabel#propertyLabel", stylesheet)
            self.assertIn("#18181B", dialog.findChildren(QFrame, "settingsSection")[0].styleSheet())
            self.assertIn("#1C1C1F", dialog.name_input.styleSheet())
            self.assertGreaterEqual(dialog.name_input.minimumHeight(), 36)
            self.assertIn("border: none", dialog.findChildren(QFrame, "settingsSection")[0].styleSheet())
            self.assertTrue(hasattr(dialog, "chk_launch_startup"))
            self.assertLess(
                dialog.findChildren(QCheckBox)[0].geometry().top(),
                dialog.chk_welcome.geometry().top(),
            )
            self.assertEqual(dialog.btn_save.minimumHeight(), dialog.btn_cancel.minimumHeight())
            self.assertIn("#3B9FE8", dialog.btn_desktop_entry.styleSheet())
            self.assertTrue(all(
                widget.findChild(QToolButton, "propertyInfo") is not None
                for widget in dialog.findChildren(QWidget, "propertyHint")
            ))
        finally:
            dialog.close()
            dialog.deleteLater()
            self.app.processEvents()

    def test_repeated_launch_activation_is_ignored_while_prelaunch_is_pending(self):
        fake = SimpleNamespace(
            prelaunch_controller=SimpleNamespace(is_pending=lambda game_id: game_id == 7),
            _show_toast=Mock(),
        )

        MainWindow._launch_mode(fake, 7, "/game", "game.exe", "umu")

        fake._show_toast.assert_called_once_with(
            "Launch is already preparing this game's cloud save."
        )

    def test_already_running_launch_continuation_never_stops_game(self):
        coordinator = Mock(return_value=SimpleNamespace(already_running=True))
        fake = SimpleNamespace(
            game_session_controller=SimpleNamespace(start=coordinator),
            _update_detail_launch_button=Mock(),
            _show_toast=Mock(),
            _stop_game=Mock(),
        )
        context = {
            "game_id": 7,
            "game_name": "Example",
            "path": "/game",
            "exe": "game.exe",
            "steam_id": "",
            "sandbox": True,
            "env_vars": {},
            "selected_mode": "umu",
            "selected_proton": "",
        }

        MainWindow._continue_launch(fake, context)

        fake._stop_game.assert_not_called()
        fake._update_detail_launch_button.assert_called_once_with(7)
        fake._show_toast.assert_called_once_with("'Example' is already running.")

    def test_cloud_settings_routes_account_work_to_cloud_center(self):
        dialog = UserSettingsDialog("Player", parent=None)
        try:
            self.assertEqual(dialog.btn_open_cloud_center.text(), "Open Cloud Center…")
            self.assertFalse(dialog.tab_buttons[3].isVisible())
            self.assertFalse(dialog.btn_review_conflicts.isVisible())
            self.assertFalse(dialog.btn_refresh_quota.isHidden())
            self.assertTrue(any(
                "Cloud Center is the single account-wide cloud surface" in label.text()
                for label in dialog.findChildren(QLabel)
            ))
        finally:
            dialog.close()
            dialog.deleteLater()
            self.app.processEvents()

    def test_cloud_backend_selector_does_not_persist_until_save(self):
        settings = QSettings("SafeLauncher", "SafeLauncher")
        original = settings.value("cloud_mode", "local", type=str)
        settings.setValue("cloud_mode", "local")
        dialog = UserSettingsDialog("Player", parent=None)
        try:
            dialog.combo_cloud_mode.setCurrentIndex(1)
            self.assertEqual(settings.value("cloud_mode", "local", type=str), "local")
            dialog.reject()
            self.assertEqual(settings.value("cloud_mode", "local", type=str), "local")
        finally:
            settings.setValue("cloud_mode", original)
            dialog.deleteLater()
            self.app.processEvents()

    def test_add_game_keeps_invalid_form_open(self):
        dialog = AddGameDialog(parent=None)
        try:
            dialog.name_input.setText("Example")
            dialog.exe_combo.setEditText("game.exe")
            dialog.add_btn.click()
            self.assertEqual(dialog.result(), 0)
            self.assertIn("existing game directory", dialog.status_label.text())
        finally:
            dialog.close()
            dialog.deleteLater()
            self.app.processEvents()

    def test_add_game_button_checked_payload_is_not_treated_as_collection(self):
        dialog = Mock()
        dialog.exec.return_value = 1  # QDialog.DialogCode.Accepted
        dialog.get_values.return_value = ("Example", "/tmp", "game.exe", "sandbox", "")
        dialog.get_steam_id.return_value = ""
        dialog.get_version_metadata.return_value = ("", "")
        dialog.get_build_id.return_value = ""
        dialog.get_build_date.return_value = ""

        service = Mock()
        service.upsert_game.return_value = 42
        fake_window = SimpleNamespace(
            sgdb_client=Mock(),
            request_manager=Mock(),
            library_service=service,
            _record_initial_steam_build=Mock(),
            _refresh_library=Mock(),
            _sync_launcher_metadata_async=Mock(),
            _show_toast=Mock(),
        )

        with patch("ui.main_window.AddGameDialog", return_value=dialog), \
                patch("ui.main_window.save_sandbox_config"):
            # QPushButton.clicked emits False/True even though the slot needs
            # no argument. This must not become the literal collection name.
            MainWindow._on_add(fake_window, True)

        service.update_collection_membership.assert_not_called()

    def test_header_view_menu_exposes_only_library_navigation(self):
        class _HeaderWindow(QMainWindow):
            def _toggle_maximize(self):
                pass

        window = _HeaderWindow()
        title_bar = CustomTitleBar(window)
        try:
            labels = [action.text() for action in title_bar.view_menu.actions()]
            self.assertEqual(labels, ["Library"])
            self.assertFalse(title_bar.btn_friends.isVisible())
        finally:
            title_bar.deleteLater()
            window.deleteLater()
            self.app.processEvents()

    def test_identity_menu_owns_profile_and_social_navigation(self):
        class _HeaderWindow(QMainWindow):
            def _toggle_maximize(self):
                pass

        window = _HeaderWindow()
        title_bar = CustomTitleBar(window)
        try:
            labels = [action.text() for action in title_bar.profile_menu.actions() if not action.isSeparator()]
            self.assertEqual(labels, ["Profile", "Friends"])
        finally:
            title_bar.deleteLater()
            window.deleteLater()
            self.app.processEvents()

    def test_cloud_badge_is_an_actionable_control(self):
        card = GameBannerWidget(42, "Test Game")
        actions = []
        card.cloudActionRequested.connect(actions.append)
        try:
            card.set_cloud_status(SyncStatus.LOCAL_NEWER)
            card.cloud_badge.click()
            self.assertEqual(actions, [42])
            self.assertIn("Cloud save actions", card.cloud_badge.accessibleName())
        finally:
            card.deleteLater()
            self.app.processEvents()

    def test_virtual_grid_ignores_unmapped_ctrl_u_shortcut(self):
        grid = VirtualizedGameGridView()
        actions = []
        grid.cloud_action_requested.connect(lambda game_id, action: actions.append((game_id, action)))
        game = (1, "Test Game", "", "game", "umu", "", "", 0, 0, "", "", "", "", "", "", "", "", 0, "")
        try:
            grid.set_games(
                [game],
                selected_ids={1},
                cloud_status_map={1: (SyncStatus.LOCAL_NEWER, None, None)},
            )
            grid.setCurrentIndex(grid.model.index(0, 0))
            grid.keyPressEvent(
                QKeyEvent(
                    QEvent.Type.KeyPress,
                    Qt.Key.Key_U,
                    Qt.KeyboardModifier.ControlModifier,
                )
            )
            self.assertEqual(actions, [])
        finally:
            grid.deleteLater()
            self.app.processEvents()

    def test_library_shortcuts_do_not_override_buttons_or_combos(self):
        button = QPushButton("Continue")
        combo = QComboBox()
        try:
            with patch("ui.main_window.QApplication.focusWidget", return_value=button):
                self.assertFalse(MainWindow._shortcut_allowed(object()))
            with patch("ui.main_window.QApplication.focusWidget", return_value=combo):
                self.assertFalse(MainWindow._shortcut_allowed(object()))
            with patch("ui.main_window.QApplication.focusWidget", return_value=None):
                self.assertTrue(MainWindow._shortcut_allowed(object()))
        finally:
            button.deleteLater()
            combo.deleteLater()

    def test_stop_action_delegates_to_game_session_controller(self):
        controller = SimpleNamespace(stop=Mock())
        MainWindow._stop_game(SimpleNamespace(game_session_controller=controller), 42)
        controller.stop.assert_called_once_with(42)

    def test_grid_empty_state_emits_add_game_action(self):
        host = LibraryViewHost()
        actions = []
        host.add_game_requested.connect(lambda: actions.append("add"))
        try:
            host.set_empty_grid_message("No games yet", show_add=True)
            self.assertEqual(host._empty_label.text(), "No games yet")
            self.assertFalse(host._empty_add_button.isHidden())
            host._empty_add_button.click()
            self.assertEqual(actions, ["add"])
            host.set_empty_grid_message("No matching games", show_add=False)
            self.assertTrue(host._empty_add_button.isHidden())
        finally:
            host.deleteLater()
            self.app.processEvents()

    def test_cloud_status_updates_every_library_renderer_and_compact_cache(self):
        host = LibraryViewHost()
        game = (
            1, "Example", "/tmp", "game", "umu", "", "", 0, 0, "", "",
            "", "", "", "", "", "", 0, "",
        )
        card = GameBannerWidget(1, "Example")
        old_local, old_cloud = object(), object()
        try:
            host.set_grid_widgets([card])
            host.virtual_grid.set_games([game])
            compact_sidebar = host.compact_container.sidebar_list
            compact_sidebar.set_games(
                [game], set(), cloud_status_cache={1: (SyncStatus.NO_SAVES, old_local, old_cloud)}
            )
            host.detail_page.current_game_id = 1

            host.update_cloud_status(1, SyncStatus.LOCAL_NEWER, old_local, old_cloud)

            self.assertEqual(card.cloud_status, SyncStatus.LOCAL_NEWER)
            self.assertEqual(
                host.virtual_grid._items_by_game_id[1].data(CLOUD_STATUS_ROLE),
                SyncStatus.LOCAL_NEWER,
            )
            row = compact_sidebar.list_widget.itemWidget(compact_sidebar.list_widget.item(0))
            self.assertEqual(row.cloud_status, SyncStatus.LOCAL_NEWER)
            self.assertEqual(
                compact_sidebar.cloud_status_cache[1],
                (SyncStatus.LOCAL_NEWER, old_local, old_cloud),
            )
            self.assertEqual(host.detail_page._cloud_status, SyncStatus.LOCAL_NEWER)

            compact_sidebar.set_games(
                [game], set(), cloud_status_cache=compact_sidebar.cloud_status_cache
            )
            rebuilt = compact_sidebar.list_widget.itemWidget(compact_sidebar.list_widget.item(0))
            self.assertEqual(rebuilt.cloud_status, SyncStatus.LOCAL_NEWER)
        finally:
            host.deleteLater()
            self.app.processEvents()

    def test_empty_library_keeps_persisted_collections_available(self):
        db = GameDatabase(":memory:")
        try:
            db.add_collection("Still Here")
            service = LibraryService(db, LibraryStateStore(LibraryController()))
            sidebar = SimpleNamespace(update_collections_list=Mock())
            view_host = SimpleNamespace(
                render_snapshot=Mock(),
                set_empty_grid_message=Mock(),
            )
            window = SimpleNamespace(
                performance_tracker=SimpleNamespace(
                    mark_library_refresh=Mock(), mark_library_render=Mock()
                ),
                selected_game=None,
                library_card_renderer=SimpleNamespace(clear=Mock()),
                library_service=service,
                games=[],
                games_by_id={},
                _resolve_missing_steam_names=Mock(),
                cloud_status_polling=SimpleNamespace(set_targets=Mock()),
                _cloud_status_targets_snapshot=Mock(return_value=()),
                _replace_library_selection=Mock(),
                _selected_library_ids=Mock(return_value=set()),
                stat_label=SimpleNamespace(setText=Mock()),
                _update_sidebar_counts=Mock(),
                search_query="",
                current_filter="",
                collection_filter="Still Here",
                current_sort=0,
                sidebar=sidebar,
                lbl_col_banner_title=SimpleNamespace(setText=Mock()),
                lbl_col_banner_stats=SimpleNamespace(setText=Mock()),
                library_view_mode="grid",
                library_navigation=SimpleNamespace(library=Mock()),
                library_view_host=view_host,
                sgdb_client=SimpleNamespace(cache_dir="/cache"),
            )

            MainWindow._refresh_library(window)

            sidebar.update_collections_list.assert_called_once_with([("Still Here", 0)])
            window.library_navigation.library.assert_called_once_with()
            snapshot = view_host.render_snapshot.call_args.args[0]
            self.assertEqual(snapshot.empty_message, "Collection 'Still Here' is empty.")
            view_host.set_empty_grid_message.assert_called_once_with(
                "Collection 'Still Here' is empty.", show_add=True
            )
        finally:
            db.close()

    def test_game_detail_shows_cloud_save_time_and_device(self):
        detail = GameDetailPageWidget()
        try:
            detail.set_cloud_status(
                SyncStatus.CLOUD_NEWER,
                SaveStats(exists=True, last_modified=1_700_000_000, device_name="Steam Deck"),
                SaveStats(exists=True, last_modified=1_700_000_100, device_name="Desktop"),
            )
            self.assertFalse(detail.lbl_cloud_metadata.isHidden())
            self.assertIn("Saved:", detail.lbl_cloud_metadata.text())
            self.assertIn("Device: Desktop", detail.lbl_cloud_metadata.text())
        finally:
            detail.deleteLater()
            self.app.processEvents()

    def test_background_cloud_restore_enters_syncing_and_targets_version(self):
        restore = Mock()
        restore.future = SimpleNamespace(add_done_callback=Mock())
        cloud = SaveStats(exists=True, cloud_version=12)
        fake = SimpleNamespace(
            running_game_ids=set(),
            _cloud_auto_restore_in_flight={},
            games_by_id={7: (7, "Example", "/saves/example", "game.exe", "umu", "", "480")},
            game_status_by_id={},
            cloud_operation_service=SimpleNamespace(
                active_operations=Mock(return_value=[]),
                request_restore=Mock(return_value=restore),
            ),
            cloud_sync_coordinator=SimpleNamespace(generation=4),
            _automatic_network_allowed=Mock(return_value=True),
            _render_cloud_status=Mock(),
            _update_detail_launch_button=Mock(),
        )
        fake._set_cloud_syncing = MainWindow._set_cloud_syncing.__get__(fake)
        self._cloud_controller(fake).maybe_restore(
            7,
            SyncStatus.CLOUD_NEWER,
            SaveStats(exists=True, last_modified=100),
            cloud,
        )

        self.assertEqual(fake.game_status_by_id[7].cloud_status, SyncStatus.SYNCING)
        fake.cloud_operation_service.request_restore.assert_called_once()
        target = fake.cloud_operation_service.request_restore.call_args.args[0]
        self.assertEqual((target.game_id, target.game_name, target.game_path), (7, "Example", "/saves/example"))
        self.assertEqual(fake.cloud_operation_service.request_restore.call_args.kwargs["target_version"], 12)
        self.assertEqual(fake.cloud_operation_service.request_restore.call_args.kwargs["tag"], "automatic-cloud-restore")

        # A second status callback cannot queue another restore for the same game.
        self._cloud_controller(fake).maybe_restore( 7, SyncStatus.CLOUD_NEWER, None, cloud)
        fake.cloud_operation_service.request_restore.assert_called_once()

    def test_background_cloud_restore_is_deferred_while_game_runs(self):
        fake = SimpleNamespace(
            running_game_ids={7},
            _cloud_auto_restore_in_flight={},
            games_by_id={7: (7, "Example", "/saves/example", "game.exe", "umu", "", "480")},
            cloud_operation_service=SimpleNamespace(
                active_operations=Mock(return_value=[]),
                request_restore=Mock(),
            ),
            _automatic_network_allowed=Mock(return_value=True),
        )

        self._cloud_controller(fake).maybe_restore(
            7,
            SyncStatus.CLOUD_NEWER,
            None,
            SaveStats(exists=True, cloud_version=12),
        )

        fake.cloud_operation_service.request_restore.assert_not_called()

    def test_background_cloud_upload_enters_syncing_and_is_automatic(self):
        upload = Mock()
        upload.future = SimpleNamespace(add_done_callback=Mock())
        fake = SimpleNamespace(
            running_game_ids=set(),
            _cloud_auto_restore_in_flight={},
            _cloud_auto_upload_in_flight={},
            games_by_id={7: (7, "Example", "/saves/example", "game.exe", "umu", "", "480")},
            game_status_by_id={},
            cloud_operation_service=SimpleNamespace(
                active_operations=Mock(return_value=[]),
                request_upload=Mock(return_value=upload),
            ),
            cloud_sync_coordinator=SimpleNamespace(generation=4),
            _automatic_network_allowed=Mock(return_value=True),
            _render_cloud_status=Mock(),
            _update_detail_launch_button=Mock(),
        )
        fake._set_cloud_syncing = MainWindow._set_cloud_syncing.__get__(fake)

        self._cloud_controller(fake).maybe_upload(
            7,
            SyncStatus.LOCAL_NEWER,
            SaveStats(exists=True, last_modified=100, device_name="Desktop"),
            SaveStats(exists=True, cloud_version=11),
        )

        self.assertEqual(fake.game_status_by_id[7].cloud_status, SyncStatus.SYNCING)
        fake.cloud_operation_service.request_upload.assert_called_once()
        self.assertEqual(
            fake.cloud_operation_service.request_upload.call_args.kwargs["tag"],
            "automatic-cloud-upload",
        )
        upload.future.add_done_callback.assert_called_once()

    def test_background_cloud_upload_success_rechecks(self):
        fake = SimpleNamespace(
            _cloud_auto_upload_in_flight={7: (4, "upload")},
            cloud_sync_coordinator=SimpleNamespace(accepts=Mock(return_value=True)),
            _update_detail_launch_button=Mock(),
            _show_toast=Mock(),
            request_cloud_recheck=Mock(),
        )
        self._cloud_controller(fake).handle_upload_done( {
            "game_id": 7,
            "game_name": "Example",
            "generation": 4,
            "success": True,
        })
        self.assertNotIn(7, fake._cloud_auto_upload_in_flight)
        fake.request_cloud_recheck.assert_called_once_with(
            [7], "automatic-upload-complete", auto_sync=False
        )

    def test_background_cloud_restore_failure_rechecks_without_retry_loop(self):
        fake = SimpleNamespace(
            _cloud_auto_restore_in_flight={7: (4, 12)},
            cloud_sync_coordinator=SimpleNamespace(
                accepts=Mock(return_value=True),
            ),
            _update_detail_launch_button=Mock(),
            _show_toast=Mock(),
            request_cloud_recheck=Mock(),
        )

        self._cloud_controller(fake).handle_restore_done(
            {
                "game_id": 7,
                "game_name": "Example",
                "generation": 4,
                "target_version": 12,
                "success": False,
                "error": "Backend unavailable",
                "guidance": "Try again later.",
            },
        )

        self.assertNotIn(7, fake._cloud_auto_restore_in_flight)
        fake.request_cloud_recheck.assert_called_once_with([7], "automatic-restore-failed")

    def test_background_cloud_restore_success_rechecks_and_allows_convergence(self):
        fake = SimpleNamespace(
            _cloud_auto_restore_in_flight={7: (4, 12)},
            cloud_sync_coordinator=SimpleNamespace(
                accepts=Mock(return_value=True),
            ),
            _update_detail_launch_button=Mock(),
            _show_toast=Mock(),
            request_cloud_recheck=Mock(),
        )

        self._cloud_controller(fake).handle_restore_done(
            {
                "game_id": 7,
                "game_name": "Example",
                "generation": 4,
                "target_version": 12,
                "success": True,
            },
        )

        self.assertNotIn(7, fake._cloud_auto_restore_in_flight)
        fake.request_cloud_recheck.assert_called_once_with(
            [7],
            "automatic-restore-complete",
            auto_sync=False,
        )

    def test_background_cloud_restore_caps_retries_for_unchanged_snapshot(self):
        restore = Mock()
        restore.future = SimpleNamespace(add_done_callback=Mock())
        cloud = SaveStats(
            exists=True,
            cloud_version=12,
            last_modified=200,
            size_bytes=100,
            file_count=4,
            device_name="Desktop",
        )
        fake = SimpleNamespace(
            running_game_ids=set(),
            _cloud_auto_restore_in_flight={},
            _cloud_auto_restore_attempts={},
            games_by_id={7: (7, "Example", "/saves/example", "game.exe", "umu", "", "480")},
            cloud_operation_service=SimpleNamespace(
                active_operations=Mock(return_value=[]),
                request_restore=Mock(return_value=restore),
            ),
            cloud_sync_coordinator=SimpleNamespace(generation=4),
            game_status_by_id={},
            _automatic_network_allowed=Mock(return_value=True),
            _render_cloud_status=Mock(),
            _update_detail_launch_button=Mock(),
        )
        fake._set_cloud_syncing = MainWindow._set_cloud_syncing.__get__(fake)

        for _ in range(3):
            fake._cloud_auto_restore_in_flight.clear()
            self._cloud_controller(fake).maybe_restore( 7, SyncStatus.CLOUD_NEWER, None, cloud
            )

        self.assertEqual(fake.cloud_operation_service.request_restore.call_count, 2)

    def test_late_restore_completion_is_ignored_during_shutdown(self):
        fake = SimpleNamespace(
            _closing=True,
            _cloud_auto_restore_in_flight={7: (4, 12)},
            _show_toast=Mock(),
            request_cloud_recheck=Mock(),
        )
        self._cloud_controller(fake).handle_restore_done( {
            "game_id": 7,
            "generation": 4,
            "target_version": 12,
            "success": True,
        })
        self.assertNotIn(7, fake._cloud_auto_restore_in_flight)
        fake.request_cloud_recheck.assert_not_called()

    def test_virtual_grid_exposes_cloud_tooltip_and_accessible_text(self):
        grid = VirtualizedGameGridView()
        game = (1, "Test Game", "", "game", "umu", "", "", 0, 0, "", "", "", "", "", "", "", "", 0, "")
        try:
            grid.set_games(
                [game],
                cloud_status_map={1: (SyncStatus.LOCAL_NEWER, None, None)},
            )
            item = grid.model.item(0, 0)
            tooltip = str(item.data(Qt.ItemDataRole.ToolTipRole))
            accessible = str(item.data(Qt.ItemDataRole.AccessibleTextRole))
            self.assertIn("automatically", tooltip.lower())
            self.assertNotIn("ctrl+u", tooltip.lower())
            self.assertIn("Test Game", accessible)
            self.assertIn("automatically", accessible.lower())
        finally:
            grid.deleteLater()
            self.app.processEvents()

    def test_cloud_action_is_deferred_until_menu_event_finishes(self):
        fake = Mock()
        fake._game_by_id.return_value = (7, "Test", "/tmp/test", "", "", "", "")

        with patch("ui.main_window.QTimer.singleShot") as single_shot:
            MainWindow._on_game_cloud_action(fake, 7, "upload")

        fake._perform_game_cloud_action.assert_not_called()
        single_shot.assert_called_once()
        self.assertEqual(single_shot.call_args.args[0], 0)

    def test_launch_failure_actions_reflow_without_gaps(self):
        dialog = SafeLaunchDialog("Test Game", process=None)
        try:
            dialog.diagnostics = LaunchDiagnostics(
                game_name="Test Game",
                return_code=143,
                output=["The runtime exited with code 143."],
            )
            dialog._configure_recovery_actions()
            dialog.stack.setCurrentWidget(dialog.page_error)
            dialog.show()
            self.app.processEvents()

            self.assertTrue(dialog.recovery_actions["safe_retry"].isVisible())
            self.assertTrue(dialog.recovery_actions["prefix"].isVisible())
            self.assertFalse(dialog.recovery_actions["edit_game"].isVisible())
            first = dialog._recovery_layout.itemAtPosition(0, 0).widget()
            second = dialog._recovery_layout.itemAtPosition(0, 1).widget()
            self.assertEqual(first.text(), "Retry safe")
            self.assertEqual(second.text(), "Prefix maintenance")
            self.assertEqual(dialog.close_log_button.objectName(), "launchCloseButton")
            self.assertEqual(len(dialog.findChildren(QPushButton, "launchCloseButton")), 1)
        finally:
            dialog.close()
            dialog.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
