"""Authoritative lifecycle model for launched game processes."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Optional

from PyQt6.QtCore import QObject, QTimer, pyqtSignal


@dataclass
class GameSession:
    game_id: int
    game_name: str
    process: object
    session_id: str = ""
    sandbox_name: str = ""
    tracker: object = None
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    exit_code: Optional[int] = None
    state: str = "running"
    failure_reason: str = ""
    diagnostics: object = None
    diagnostics_path: str = ""
    observed: bool = False
    diagnostics_finalized: bool = False

    @property
    def is_live(self) -> bool:
        return bool(self.process and self.process.poll() is None)


class GameSessionManager(QObject):
    """Own one authoritative session per running game."""

    session_started = pyqtSignal(object)
    session_state_changed = pyqtSignal(object)
    session_observed = pyqtSignal(object)
    session_finished = pyqtSignal(object)
    session_failed = pyqtSignal(object)
    session_diagnostics_ready = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sessions: dict[int, GameSession] = {}
        self._observer = QTimer(self)
        self._observer.setInterval(200)
        self._observer.timeout.connect(self.observe)

    def start(self, game_id: int, game_name: str, process, session_id: str = "") -> GameSession:
        existing = self._sessions.get(game_id)
        if existing and existing.is_live:
            raise RuntimeError(f"Game '{game_name}' is already running")
        session = GameSession(
            game_id=game_id,
            game_name=game_name,
            process=process,
            session_id=session_id,
            sandbox_name=getattr(process, "safelauncher_sandbox_name", "") or "",
        )
        self._sessions[game_id] = session
        if not self._observer.isActive():
            self._observer.start()
        self.session_started.emit(session)
        return session

    def get(self, game_id: int) -> Optional[GameSession]:
        return self._sessions.get(game_id)

    def active(self) -> list[GameSession]:
        return [session for session in self._sessions.values() if session.state in {"starting", "running", "stopping"}]

    def active_game_ids(self) -> set[int]:
        return {session.game_id for session in self.active() if session.is_live or session.state == "stopping"}

    def attach_tracker(self, game_id: int, tracker) -> Optional[GameSession]:
        session = self._sessions.get(game_id)
        if session is None:
            return None
        session.tracker = tracker
        return session

    def attach_diagnostics(self, game_id: int, diagnostics) -> Optional[GameSession]:
        session = self._sessions.get(game_id)
        if session is not None:
            session.diagnostics = diagnostics
        return session

    def mark_observed(self, game_id: int) -> Optional[GameSession]:
        session = self._sessions.get(game_id)
        if session is not None and not session.observed:
            session.observed = True
            self.session_observed.emit(session)
            self.session_state_changed.emit(session)
        return session

    def observe(self) -> None:
        """Reconcile every managed process once per observer tick."""
        for session in list(self.active()):
            process = session.process
            if process is None:
                self.finish(session.game_id, reason="session has no process")
                continue
            try:
                return_code = process.poll()
            except Exception as exc:
                self.finish(session.game_id, reason=f"process observation failed: {exc}")
                continue
            if return_code is not None:
                self.finish(session.game_id, exit_code=return_code)

    def stop_observing(self) -> None:
        """Stop scheduling observations during application shutdown."""
        if self._observer.isActive():
            self._observer.stop()

    def start_observing(self) -> None:
        """Resume observations when a user cancels application shutdown."""
        if self.active() and not self._observer.isActive():
            self._observer.start()

    def finalize_diagnostics(self, game_id: int, diagnostics) -> str:
        """Persist one final report for a session and make it authoritative."""
        session = self._sessions.get(game_id)
        if session is not None and session.diagnostics_finalized:
            return session.diagnostics_path
        from core.launch_diagnostics import persist_diagnostics
        path = persist_diagnostics(diagnostics)
        if session is not None:
            session.diagnostics = diagnostics
            session.diagnostics_path = path or ""
            session.diagnostics_finalized = True
        self.session_diagnostics_ready.emit(session or diagnostics)
        return path

    def mark_stopping(self, game_id: int) -> Optional[GameSession]:
        session = self._sessions.get(game_id)
        if session is None or session.state in {"exited", "failed"}:
            return session
        session.state = "stopping"
        self.session_state_changed.emit(session)
        return session

    def finish(self, game_id: int, exit_code: Optional[int] = None, reason: str = "") -> Optional[GameSession]:
        session = self._sessions.get(game_id)
        if session is None or session.state in {"exited", "failed"}:
            return session
        if exit_code is not None:
            session.exit_code = exit_code
        elif session.process is not None:
            try:
                session.exit_code = session.process.poll()
            except Exception:
                session.exit_code = None
        else:
            session.exit_code = None
        session.finished_at = time.time()
        session.failure_reason = reason
        session.state = "failed" if reason else "exited"
        if not self.active() and self._observer.isActive():
            self._observer.stop()
        self.session_state_changed.emit(session)
        if reason:
            self.session_failed.emit(session)
        else:
            self.session_finished.emit(session)
        return session

    def remove(self, game_id: int) -> Optional[GameSession]:
        removed = self._sessions.pop(game_id, None)
        if not self.active() and self._observer.isActive():
            self._observer.stop()
        return removed

    def release(self, game_id: int) -> Optional[GameSession]:
        """Release a terminal session after its consumers finish cleanup."""
        session = self._sessions.get(game_id)
        if session is None or session.state not in {"exited", "failed"}:
            return None
        if session.diagnostics is not None and not session.diagnostics_finalized:
            return None
        return self.remove(game_id)

    def clear_finished(self) -> None:
        for game_id, session in list(self._sessions.items()):
            if session.state in {"exited", "failed"} and (
                session.diagnostics is None or session.diagnostics_finalized
            ):
                self._sessions.pop(game_id, None)
