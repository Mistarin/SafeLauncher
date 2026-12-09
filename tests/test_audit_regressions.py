"""Regression tests for critical bugs fixed during the full codebase audit."""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt6.QtWidgets import QApplication, QLabel

from core.achievement_watcher import parse_achievements_state
from core.archive_extractor import extract_archive_sandboxed
from core.cloud_save_sync import CloudSaveSyncEngine, SaveStats, SyncStatus
from core.firejail_runner import FirejailSandboxRunner
from core.game_session import GameSessionManager
from core.ludusavi_installer import _download_ludusavi
from core.safe_thread import TaskSupervisor
from database import GameDatabase


class CoreAuditRegressionTests(unittest.TestCase):
    def test_firejail_launch_quotes_metacharacters_and_blocks_exe_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp) / "O'Brien's Game (2025) $(id)"
            game_dir.mkdir()
            exe = game_dir / "game.sh"
            exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            captured = {}

            def _fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                proc = MagicMock()
                proc.pid = 12345
                return proc

            runner = FirejailSandboxRunner()
            with patch.object(
                FirejailSandboxRunner,
                "check_dependencies",
                return_value={"firejail": True, "umu-run": True, "wine": True, "gamescope": False},
            ), patch("core.firejail_runner.subprocess.Popen", side_effect=_fake_popen):
                runner.launch(
                    str(game_dir),
                    "game.sh",
                    mode="linux",
                    sandbox=True,
                    env_vars={"GOOD_VAR": "1", "1INVALID": "3"},
                )

            shell_script = captured["cmd"] if isinstance(captured["cmd"], str) else " ".join(captured["cmd"])
            self.assertIn("printf '%s\\n'", shell_script)
            self.assertNotIn("echo '", shell_script)
            self.assertIn("--env=GOOD_VAR=1", shell_script)
            self.assertNotIn("1INVALID", shell_script)

            with self.assertRaises(ValueError):
                runner.launch(
                    str(game_dir),
                    "../../bin/sh",
                    mode="linux",
                    sandbox=True,
                )

    def test_archive_extractor_blocks_symlink_escape_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            dest = Path(tmp) / "dest"
            archive = Path(tmp) / "game.tar"
            archive.write_bytes(b"")

            class FakeProc:
                def __init__(self, cmd, **_kwargs):
                    idx = cmd.index("-C")
                    staging = Path(cmd[idx + 1])
                    os.symlink(str(outside), str(staging / "escape"))
                    (staging / "safe.txt").write_text("ok", encoding="utf-8")
                    self.returncode = 0
                    self.stderr = io.StringIO("")
                    self.stdout = io.StringIO("")

                def poll(self):
                    return 0

                def communicate(self):
                    return ("", "")

                def wait(self, timeout=None):
                    return 0

            with patch("core.archive_extractor.shutil.which", return_value="/usr/bin/fake"), \
                 patch("core.archive_extractor.subprocess.Popen", FakeProc):
                ok = extract_archive_sandboxed(str(archive), str(dest))

            self.assertTrue(ok)
            self.assertTrue((dest / "safe.txt").is_file())
            self.assertFalse((dest / "escape").exists())
            self.assertFalse(os.path.islink(dest / "escape"))
            leftover = [p for p in os.listdir(tmp) if p.startswith(".safelauncher-extract-")]
            self.assertEqual(leftover, [])

    def test_playtime_checkpoint_preserves_baseline_and_stays_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = GameDatabase(os.path.join(tmp, "games.db"))
            try:
                game_id = db.add_game("Baseline Game", tmp, "game.exe", "umu")
                db.add_playtime(game_id, 600)
                sid = db.create_playtime_session(game_id, started_at=1000)
                db.checkpoint_playtime_session(sid, 120, ended_at=1120)
                self.assertEqual(db.get_all_games()[0].playtime_seconds, 720)
                # Repeating the same checkpoint must stay idempotent
                db.checkpoint_playtime_session(sid, 120, ended_at=1120)
                self.assertEqual(db.get_all_games()[0].playtime_seconds, 720)
                # Advancing adds only the delta
                db.checkpoint_playtime_session(sid, 180, ended_at=1180)
                self.assertEqual(db.get_all_games()[0].playtime_seconds, 780)
                # Nonexistent favorite toggle returns False
                self.assertFalse(db.toggle_favorite(999999))
            finally:
                db.close()

    def test_cloud_sync_detects_multidevice_conflict(self):
        local_stats = SaveStats(exists=True, last_modified=1800.0, file_count=2, size_bytes=1024)
        cloud_stats = SaveStats(
            exists=True, last_modified=2000.0, file_count=2, size_bytes=1024,
            cloud_version=5, device_name="Laptop",
        )
        with patch.object(CloudSaveSyncEngine, "get_local_save_stats", return_value=(local_stats, [])), \
             patch("core.cloud_save_sync.backend_active", return_value=True), \
             patch("core.cloud_save_sync._cloud_auth_configured", return_value=True), \
             patch("core.cloud_save_sync.resolve_cloud_game_ref", return_value=SimpleNamespace(name_key="example")), \
             patch.object(CloudSaveSyncEngine, "_remote_stats", return_value=(cloud_stats, {})), \
             patch("core.cloud_save_sync.get_active_save_version", return_value=4), \
             patch("core.cloud_save_sync.get_active_save_mtime", return_value=1500.0):
            status, _loc, _cld = CloudSaveSyncEngine.check_sync_status("Example", "/tmp/game", "")

        self.assertEqual(status, SyncStatus.CONFLICT)

    def test_ludusavi_installer_extracts_and_replaces_binary_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_buf = io.BytesIO()
            with tarfile.open(fileobj=archive_buf, mode="w:gz") as tar:
                payload = b"#!/bin/sh\necho ludusavi\n"
                ti = tarfile.TarInfo("ludusavi")
                ti.size = len(payload)
                tar.addfile(ti, io.BytesIO(payload))
            archive_bytes = archive_buf.getvalue()

            fake_resp = MagicMock()
            fake_resp.iter_content.return_value = [archive_bytes]
            fake_resp.raise_for_status = MagicMock()
            fake_resp.close = MagicMock()

            bin_dir = os.path.join(tmp, "bin")
            os.makedirs(bin_dir, exist_ok=True)
            bin_path = os.path.join(bin_dir, "ludusavi")
            Path(bin_path).write_bytes(b"old-binary")

            with patch("requests.get", return_value=fake_resp):
                result_path = _download_ludusavi(bin_path)

            self.assertEqual(result_path, bin_path)
            self.assertTrue(os.path.isfile(bin_path))
            self.assertEqual(Path(bin_path).read_bytes(), b"#!/bin/sh\necho ludusavi\n")
            self.assertTrue(os.access(bin_path, os.X_OK))

    def test_achievement_watcher_ignores_locked_progress_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "achievements.json"
            path.write_text(json.dumps({
                "LOCKED_PROGRESS": {"earned": False, "progress": 3, "max_progress": 10},
                "UNLOCKED_ONE": {"earned": True, "earned_time": 1700000000},
            }), encoding="utf-8")

            parsed = parse_achievements_state(path)
            self.assertNotIn("LOCKED_PROGRESS", parsed)
            self.assertEqual(parsed.get("UNLOCKED_ONE"), 1700000000.0)


class UiAuditRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_game_session_finish_with_none_process_stops_idle_timer(self):
        manager = GameSessionManager()
        try:
            session = manager.start(1, "NoProc", None)
            self.assertTrue(manager._observer.isActive())
            manager.finish(1, exit_code=0)
            self.assertEqual(session.state, "exited")
            self.assertFalse(manager._observer.isActive())
        finally:
            manager._observer.stop()

    def test_media_gallery_dialogs_populate_popup_layout(self):
        from ui.dialogs.media_dialogs import ScreenshotGalleryDialog, VideoGalleryDialog

        with tempfile.TemporaryDirectory() as tmp:
            s_dlg = ScreenshotGalleryDialog(1, "Example", parent=None)
            v_dlg = VideoGalleryDialog(1, "Example", output_dir=tmp, parent=None)
            try:
                self.assertGreater(len(s_dlg.findChildren(QLabel)), 0)
                self.assertGreater(len(v_dlg.findChildren(QLabel)), 0)
            finally:
                s_dlg.close()
                v_dlg.close()
                s_dlg.deleteLater()
                v_dlg.deleteLater()
                self.app.processEvents()

    def test_account_dialog_relative_time_units(self):
        from ui.dialogs.account_dialog import _relative_time

        now = time.time()
        self.assertEqual(_relative_time(now - 30), "just now")
        self.assertIn("mins ago", _relative_time(now - 600))
        self.assertIn("hrs ago", _relative_time(now - 7200))
        self.assertIn("days ago", _relative_time(now - 3 * 86400))

    def test_virtual_grid_banner_proxy_set_update_status(self):
        from ui.components.virtual_grid import BannerProxy

        grid = MagicMock()
        proxy = BannerProxy(42, grid)
        proxy.set_update_status("available", source="live", checked_at=100.0)
        grid.update_update_state.assert_called_once()

    def test_task_supervisor_cancel_all_suppresses_late_callback(self):
        called = []
        sup = TaskSupervisor(None)
        try:
            worker = sup.start(
                "late-cb",
                lambda: (time.sleep(0.05), "value")[1],
                lambda result: called.append(result),
            )
            sup.cancel_all(wait_ms=200)
            self.app.processEvents()
            self.assertFalse(worker.isRunning())
            self.assertEqual(called, [])
        finally:
            sup.shutdown()


if __name__ == "__main__":
    unittest.main()
