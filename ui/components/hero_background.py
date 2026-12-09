import os
from typing import Optional
from PyQt6.QtWidgets import QWidget
from PyQt6.QtCore import Qt, QVariantAnimation, QEasingCurve
from PyQt6.QtGui import QPixmap, QColor, QPainter, QLinearGradient

from core.logger import get_logger

logger = get_logger("hero_background")


class HeroBackgroundWidget(QWidget):
    """Custom background container widget that renders a blurred 16:9 hero image with smooth cross-fade animation."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_pixmap = None
        self.target_pixmap = None
        self.opacity = 1.0
        self._current_image_path: Optional[str] = None
        self._clearing = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        
        self.fade_anim = QVariantAnimation(self)
        self.fade_anim.setDuration(350)
        self.fade_anim.setStartValue(0.0)
        self.fade_anim.setEndValue(1.0)
        self.fade_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.fade_anim.valueChanged.connect(self._on_fade_value_changed)
        self.fade_anim.finished.connect(self._on_fade_finished)

    def _on_fade_value_changed(self, value):
        self.opacity = value
        self.update()

    def _on_fade_finished(self):
        if self._clearing:
            self.current_pixmap = None
            self.target_pixmap = None
            self._clearing = False
        elif self.target_pixmap:
            self.current_pixmap = self.target_pixmap
            self.target_pixmap = None
        self.opacity = 1.0
        self.update()

    def set_hero_image(self, image_path: Optional[str]):
        if image_path and os.path.exists(image_path):
            if image_path == self._current_image_path and self.current_pixmap is not None:
                return
            self._current_image_path = image_path
            original = QPixmap(image_path)
            if not original.isNull():
                new_pix = self._process_blurred_pixmap(original)
                if self.current_pixmap is None:
                    self.current_pixmap = new_pix
                    self.opacity = 1.0
                    self._clearing = False
                    self.update()
                else:
                    self.target_pixmap = new_pix
                    self._clearing = False
                    self.fade_anim.stop()
                    self.fade_anim.setStartValue(0.0)
                    self.fade_anim.setEndValue(1.0)
                    self.fade_anim.start()
                return

        self._current_image_path = None
        # Smooth fade out if clearing background
        if self.current_pixmap is not None:
            self.target_pixmap = None
            self._clearing = True
            self.fade_anim.stop()
            self.fade_anim.setStartValue(1.0)
            self.fade_anim.setEndValue(0.0)
            self.fade_anim.start()
        else:
            self.current_pixmap = None
            self.target_pixmap = None
            self.update()

    def _process_blurred_pixmap(self, original: QPixmap) -> QPixmap:
        """Create a heavily blurred and darkened 1920x1080 background pixmap while preserving aspect ratio."""
        w, h = 1920, 1080
        scaled_down = original.scaled(w // 8, h // 8, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        blurred = scaled_down.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        
        res = QPixmap(w, h)
        res.fill(QColor(18, 18, 20))
        
        painter = QPainter(res)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        crop_x = max(0, (blurred.width() - w) // 2)
        crop_y = max(0, (blurred.height() - h) // 2)
        painter.drawPixmap(0, 0, blurred, crop_x, crop_y, w, h)
        
        gradient = QLinearGradient(0, 0, 0, h)
        gradient.setColorAt(0.0, QColor(18, 18, 20, 180))
        gradient.setColorAt(0.4, QColor(18, 18, 20, 210))
        gradient.setColorAt(1.0, QColor(18, 18, 20, 240))
        painter.fillRect(0, 0, w, h, gradient)
        
        painter.end()
        return res

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return

        painter = QPainter(self)
        if not painter.isActive():
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        # Base background fill
        painter.fillRect(self.rect(), QColor(18, 18, 20))

        try:
            # Paint current background pixmap (cached per size + source cacheKey)
            if self.current_pixmap and not self.current_pixmap.isNull():
                curr_key = (self.current_pixmap.cacheKey(), w, h)
                scaled_curr = getattr(self, "_scaled_curr_cache", None)
                if getattr(self, "_scaled_curr_key", None) != curr_key or scaled_curr is None:
                    scaled_curr = self.current_pixmap.scaled(
                        self.size(),
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._scaled_curr_key = curr_key
                    self._scaled_curr_cache = scaled_curr
                if not scaled_curr.isNull() and scaled_curr.width() >= w and scaled_curr.height() >= h:
                    crop_x = max(0, (scaled_curr.width() - w) // 2)
                    crop_y = max(0, (scaled_curr.height() - h) // 2)
                    if self.target_pixmap:
                        painter.setOpacity(max(0.0, 1.0 - self.opacity))
                    else:
                        painter.setOpacity(self.opacity)
                    painter.drawPixmap(0, 0, scaled_curr, crop_x, crop_y, w, h)

            # Paint target background pixmap fading in over current (cached per size + source cacheKey)
            if self.target_pixmap and not self.target_pixmap.isNull():
                tgt_key = (self.target_pixmap.cacheKey(), w, h)
                scaled_target = getattr(self, "_scaled_target_cache", None)
                if getattr(self, "_scaled_target_key", None) != tgt_key or scaled_target is None:
                    scaled_target = self.target_pixmap.scaled(
                        self.size(),
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._scaled_target_key = tgt_key
                    self._scaled_target_cache = scaled_target
                if not scaled_target.isNull() and scaled_target.width() >= w and scaled_target.height() >= h:
                    crop_x = max(0, (scaled_target.width() - w) // 2)
                    crop_y = max(0, (scaled_target.height() - h) // 2)
                    painter.setOpacity(self.opacity)
                    painter.drawPixmap(0, 0, scaled_target, crop_x, crop_y, w, h)
        except Exception:
            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)

        painter.end()
