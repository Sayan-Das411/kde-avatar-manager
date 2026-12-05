"""PyQt5 crop editor — modern dark-studio square & circular avatar cropper.

Performance design
------------------
- The source PIL image is pre-scaled once at load time to a display-fit QPixmap
  (stored in self._display_pm).  paintEvent never touches PIL during drag.
- A separate "fast source" (max 800 px, BILINEAR) is pre-built for preview
  cropping so the preview never has to crop a 3000-px original.
- Preview updates are throttled to ~30 fps via a QTimer so rapid mouse moves
  don't pile up work.
- QFont::fromString warnings from KDE's font config are silently suppressed via
  a custom Qt message handler installed once per process.

Controls
--------
- Drag inside crop square  → move
- Drag any corner bracket  → resize (keeps opposite corner anchored)
- Scroll wheel / slider    → resize (±5%)
- Arrow keys               → nudge 1 px  (Shift → 10 px)
- + / −                    → resize
- Center / Max Fit buttons → re-centre or expand crop to max square
- Enter / Return           → Save Crop
- Esc                      → Skip image

Return values of open_crop_editor()
------------------------------------
- dict {x, y, size}  — user saved a crop
- None               — user skipped (closed window or clicked Skip)
- EDITOR_QUIT        — user clicked Quit (stop configure-all)
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image
from PyQt5.QtCore import QPoint, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

PREVIEW_SIZE = 152  # px — circular preview diameter
HANDLE_HIT = 16  # px — corner hit-test target radius
HANDLE_ARM = 14  # px — visual L-bracket arm length
MIN_CROP_PX = 32  # minimum crop size in image pixels

_MAX_DISPLAY_PX = 1800
_MAX_PREVIEW_SRC_PX = 800

_STUDIO_QSS = """
QMainWindow {
    background-color: #0f1116;
    color: #e6eaf2;
}
QWidget#rootContainer {
    background-color: #0f1116;
}
QFrame#headerBar {
    background-color: #161922;
    border: 1px solid #242936;
    border-radius: 10px;
}
QLabel#fileTitle {
    color: #f3f6fc;
    font-size: 14px;
    font-weight: 600;
}
QLabel#metaBadge {
    background-color: #1e2330;
    color: #9aa7bd;
    border: 1px solid #2b3242;
    border-radius: 6px;
    padding: 3px 9px;
    font-size: 11px;
    font-weight: 500;
}
QLabel#progressBadge {
    background-color: #182b3a;
    color: #5cc8ff;
    border: 1px solid #284b66;
    border-radius: 6px;
    padding: 3px 10px;
    font-size: 11px;
    font-weight: 600;
}
QFrame#canvasFrame {
    background-color: #12151c;
    border: 1px solid #242936;
    border-radius: 12px;
}
QFrame#sidebarCard {
    background-color: #161922;
    border: 1px solid #242936;
    border-radius: 12px;
}
QFrame#innerPanel {
    background-color: #1c202b;
    border: 1px solid #282e3d;
    border-radius: 10px;
}
QLabel#sectionLabel {
    color: #8f9bb3;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.2px;
}
QLabel#coordPill {
    background-color: #13161e;
    color: #c7d2e5;
    border: 1px solid #272d3c;
    border-radius: 7px;
    padding: 5px 8px;
    font-family: monospace;
    font-size: 11px;
}
QLabel#shortcutText {
    color: #8f9bb3;
    font-size: 11px;
    line-height: 1.45;
}
QPushButton {
    background-color: #212633;
    color: #dce3f0;
    border: 1px solid #2f3647;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 12px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #2a3040;
    border-color: #3e485e;
}
QPushButton:pressed {
    background-color: #1c202b;
}
QPushButton#saveBtn {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2b9cd8, stop:1 #4c6ef5);
    color: #ffffff;
    border: 1px solid #48b2ea;
    border-radius: 8px;
    padding: 10px 14px;
    font-size: 13px;
    font-weight: 700;
}
QPushButton#saveBtn:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3ab0ee, stop:1 #5f7ff8);
    border-color: #74ccff;
}
QPushButton#saveBtn:pressed {
    background: #2386bb;
}
QPushButton#quitBtn {
    background-color: #1d1a21;
    color: #e58e8e;
    border: 1px solid #44282e;
}
QPushButton#quitBtn:hover {
    background-color: #3a1f25;
    color: #ffb3b3;
    border-color: #753944;
}
"""


class EditorQuit:
    """Typed singleton sentinel returned by open_crop_editor when user clicks Quit.

    Using a class instead of ``object()`` lets callers annotate against
    ``EditorQuit`` and lets mypy verify ``result is EDITOR_QUIT`` checks.
    """

    _instance: EditorQuit | None = None

    def __new__(cls) -> EditorQuit:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "EDITOR_QUIT"


# Module-level singleton — callers use `result is EDITOR_QUIT`
EDITOR_QUIT: EditorQuit = EditorQuit()


# ── Silence KDE font-config Qt warnings ───────────────────────────────────────


def _qt_msg_handler(msg_type: int, context, message: str) -> None:
    """Drop harmless 'QFont::fromString: Invalid description' noise from KDE."""
    if "QFont::fromString" in message:
        return
    import sys as _sys

    _sys.stderr.write(message + "\n")


# ── PIL ↔ QImage helper ───────────────────────────────────────────────────────


def _pil_to_qimage(pil_img: Image.Image) -> QImage:
    pil_img = pil_img.convert("RGBA")
    data = pil_img.tobytes("raw", "RGBA")
    qimg = QImage(data, pil_img.width, pil_img.height, 4 * pil_img.width, QImage.Format_RGBA8888)
    qimg._buffer = data  # prevent GC — QImage does NOT copy the buffer
    return qimg


def _pil_to_pixmap(pil_img: Image.Image) -> QPixmap:
    return QPixmap.fromImage(_pil_to_qimage(pil_img))


# ── Circular preview widget ───────────────────────────────────────────────────


class CirclePreview(QWidget):
    """Live circular avatar preview — throttled to <=30 fps so it never blocks drag."""

    def __init__(
        self,
        fast_src: Image.Image,
        fast_scale: float,
        size: int = PREVIEW_SIZE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._fast_src = fast_src
        self._fast_scale = fast_scale
        self._pixmap: QPixmap | None = None
        # Add 8px outer margin so the accent halo ring renders cleanly without clipping
        self._pad = 6
        self.setFixedSize(size + self._pad * 2, size + self._pad * 2)

        self._pending: dict | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._flush)

    def update_crop(self, crop: dict) -> None:
        """Queue a preview redraw for the given crop (original image coords)."""
        self._pending = crop
        if not self._timer.isActive():
            self._flush()

    def _flush(self) -> None:
        if self._pending is None:
            return
        crop = self._pending
        self._pending = None

        x = int(crop["x"] * self._fast_scale)
        y = int(crop["y"] * self._fast_scale)
        s = max(1, int(crop["size"] * self._fast_scale))
        iw, ih = self._fast_src.size
        x = max(0, min(x, iw - 1))
        y = max(0, min(y, ih - 1))
        s = max(1, min(s, iw - x, ih - y))

        side = self.width() - self._pad * 2
        cropped = self._fast_src.crop((x, y, x + s, y + s)).resize((side, side), Image.BILINEAR)
        self._pixmap = _pil_to_pixmap(cropped)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        pad = self._pad
        s = self.width() - pad * 2

        # Outer subtle accent halo
        halo_grad = QLinearGradient(pad, pad, pad + s, pad + s)
        halo_grad.setColorAt(0.0, QColor("#3daee9"))
        halo_grad.setColorAt(1.0, QColor("#6384ff"))

        p.setPen(QPen(QColor(61, 174, 233, 55), 4))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(pad - 2, pad - 2, s + 4, s + 4)

        if self._pixmap:
            clip = QPainterPath()
            clip.addEllipse(pad, pad, s, s)
            p.setClipPath(clip)
            p.drawPixmap(pad, pad, self._pixmap)
            p.setClipping(False)
        else:
            p.setBrush(QColor(35, 40, 52))
            p.setPen(Qt.NoPen)
            p.drawEllipse(pad, pad, s, s)

        p.setPen(QPen(halo_grad, 2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(pad, pad, s, s)


# ── Pure interaction & animation math helpers ────────────────────────────────


def _corner_delta(u: float, v: float) -> float:
    """Compute continuous square resize delta from outward corner displacements (u, v).

    When dragging both axes outward or both inward (u * v >= 0), tracks the
    dominant axis 1:1. When dragging outward on one axis and inward on the other
    (u * v < 0), blends cleanly via (u + v) so crossing |u| == |v| never jumps.
    """
    if u * v >= 0:
        return u if abs(u) >= abs(v) else v
    return u + v


def _smooth_slider_step(
    visual: float,
    target: float,
    min_val: int,
    max_val: int,
    factor: float = 0.28,
) -> tuple[float, bool]:
    """Advance visual slider position smoothly toward target.

    Returns ``(new_visual, done)`` where ``done`` is True once the indicator
    has converged within sub-pixel threshold of ``target``.
    """
    span = max(1, max_val - min_val)
    diff = float(target) - float(visual)
    if abs(diff) / span <= 0.0015:
        return float(target), True
    return float(visual) + diff * factor, False


# ── Custom Apple Liquid Glass pill slider ────────────────────────────────────


class LiquidGlassSlider(QWidget):
    """Pill-shaped Apple Liquid Glass horizontal slider with smooth value tracking."""

    valueChanged = pyqtSignal(int)

    _PILL_W = 36.0
    _PILL_H = 18.0
    _TRACK_H = 6.0
    _MARGIN_X = 6.0

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._min = 0
        self._max = 100
        self._value = 0
        self._visual_value = 0.0
        self._dragging = False
        self._track_dragging = False
        self._pressed = False
        self._hovered = False
        self._press_x = 0.0
        self._drag_offset_x = 0.0

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_anim_tick)

    def minimum(self) -> int:
        return self._min

    def maximum(self) -> int:
        return self._max

    def value(self) -> int:
        return self._value

    def setMinimum(self, value: int) -> None:  # noqa: N802
        self._min = int(value)
        if self._max < self._min:
            self._max = self._min
        self._value = max(self._min, min(self._value, self._max))
        self._visual_value = max(float(self._min), min(self._visual_value, float(self._max)))
        self.update()

    def setMaximum(self, value: int) -> None:  # noqa: N802
        self._max = max(self._min, int(value))
        self._value = max(self._min, min(self._value, self._max))
        self._visual_value = max(float(self._min), min(self._visual_value, float(self._max)))
        self.update()

    def setRange(self, minimum: int, maximum: int) -> None:  # noqa: N802
        self._min = int(minimum)
        self._max = max(self._min, int(maximum))
        self._value = max(self._min, min(self._value, self._max))
        self._visual_value = max(float(self._min), min(self._visual_value, float(self._max)))
        self.update()

    def snap_visual(self) -> None:
        """Immediately align the visual pill head to the logical value."""
        self._anim_timer.stop()
        self._visual_value = float(self._value)
        self.update()

    def setValue(self, value: int, *, animate: bool = True) -> None:  # noqa: N802
        """Set slider value; smoothly animates pill head unless disabled or dragging."""
        clamped = max(self._min, min(int(value), self._max))
        changed = clamped != self._value
        self._value = clamped
        if self._dragging or not animate:
            self._anim_timer.stop()
            self._visual_value = float(clamped)
            self.update()
        else:
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        if changed:
            self.valueChanged.emit(clamped)

    def _on_anim_tick(self) -> None:
        new_vis, done = _smooth_slider_step(
            self._visual_value,
            float(self._value),
            self._min,
            self._max,
        )
        self._visual_value = new_vis
        if done:
            self._anim_timer.stop()
        self.update()

    def _track_bounds(self) -> tuple[float, float, float, float]:
        gx = self._MARGIN_X
        gw = max(1.0, float(self.width()) - 2.0 * self._MARGIN_X)
        min_cx = gx + self._PILL_W * 0.5
        max_cx = max(min_cx, gx + gw - self._PILL_W * 0.5)
        return gx, gw, min_cx, max_cx

    def _fraction_for(self, val: float) -> float:
        span = self._max - self._min
        if span <= 0:
            return 0.0
        return max(0.0, min(1.0, (val - self._min) / float(span)))

    def _cx_to_float_value(self, cx: float) -> float:
        _, _, min_cx, max_cx = self._track_bounds()
        usable = max_cx - min_cx
        if usable <= 0 or self._max <= self._min:
            return float(self._min)
        t = max(0.0, min(1.0, (cx - min_cx) / usable))
        return self._min + t * float(self._max - self._min)

    def _pill_center_x(self, val: float) -> float:
        _, _, min_cx, max_cx = self._track_bounds()
        return min_cx + self._fraction_for(val) * (max_cx - min_cx)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        pos_x = float(event.pos().x())
        vis_cx = self._pill_center_x(self._visual_value)
        self._pressed = True
        self._press_x = pos_x

        if abs(pos_x - vis_cx) <= (self._PILL_W * 0.5 + 4.0):
            # Grabbed directly on the liquid glass pill — zero-jump 1:1 tracking
            self._dragging = True
            self._track_dragging = False
            self._drag_offset_x = pos_x - vis_cx
            self._anim_timer.stop()
            self.update()
        else:
            # Clicked along track — smoothly glide pill toward clicked point
            self._dragging = False
            self._track_dragging = True
            target = round(self._cx_to_float_value(pos_x))
            self.setValue(target, animate=True)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos_x = float(event.pos().x())
        if self.rect().contains(event.pos()):
            self.setCursor(Qt.PointingHandCursor)

        if self._track_dragging and abs(pos_x - self._press_x) > 4.0:
            self._track_dragging = False
            self._dragging = True
            self._drag_offset_x = 0.0
            self._anim_timer.stop()

        if not self._dragging:
            return

        target_cx = pos_x - self._drag_offset_x
        fval = self._cx_to_float_value(target_cx)
        clamped = max(self._min, min(round(fval), self._max))
        self._visual_value = fval
        if clamped != self._value:
            self._value = clamped
            self.valueChanged.emit(clamped)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = False
            self._dragging = False
            self._track_dragging = False
            # Snap any subpixel remainder cleanly onto integer value
            if abs(self._visual_value - self._value) > 0.01 and not self._anim_timer.isActive():
                self._anim_timer.start()
            self.update()

    def enterEvent(self, _event) -> None:  # noqa: N802
        self._hovered = True
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hovered = False
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        step = max(1, (self._max - self._min) // 25)
        delta = step if event.angleDelta().y() > 0 else -step
        self.setValue(self._value + delta, animate=True)
        event.accept()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)

        h = float(self.height())
        gx, gw, min_cx, max_cx = self._track_bounds()
        gy = (h - self._TRACK_H) * 0.5
        track_radius = self._TRACK_H * 0.5

        t = self._fraction_for(self._visual_value)
        cx = min_cx + t * (max_cx - min_cx)
        cy = h * 0.5

        # ── 1. Recessed track capsule ─────────────────────────────────────────
        track_rect = QRectF(gx, gy, gw, self._TRACK_H)
        track_path = QPainterPath()
        track_path.addRoundedRect(track_rect, track_radius, track_radius)

        p.fillPath(track_path, QColor(14, 17, 25))
        p.setPen(QPen(QColor(255, 255, 255, 22), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(track_path)

        # ── 2. Active luminous gradient fill (ends smoothly inside glass lens) ─
        fill_w = t * gw
        if fill_w > 0.5:
            p.save()
            p.setClipPath(track_path)
            fill_grad = QLinearGradient(gx, 0.0, gx + gw, 0.0)
            fill_grad.setColorAt(0.0, QColor("#3daee9"))
            fill_grad.setColorAt(1.0, QColor("#6384ff"))
            p.fillRect(QRectF(gx, gy, fill_w, self._TRACK_H), fill_grad)
            # Subtle top inner gleam along active segment
            p.fillRect(
                QRectF(gx, gy, fill_w, 1.4),
                QColor(215, 245, 255, 95),
            )
            p.restore()

        # ── 3. Ambient shadow & active cyan halo behind pill head ─────────────
        active = self._hovered or self._pressed or self._dragging
        pw = self._PILL_W + (2.5 if self._pressed else (1.0 if self._hovered else 0.0))
        ph = self._PILL_H + (1.0 if self._pressed else 0.0)
        pill_rx = ph * 0.5
        pill = QRectF(cx - pw * 0.5, cy - ph * 0.5, pw, ph)

        # Two-stage soft drop shadow
        for dy, alpha, grow in ((2.2, 72, 1.5), (1.0, 96, 0.4)):
            sh_rect = pill.adjusted(-grow, -grow + dy, grow, grow + dy)
            sh_path = QPainterPath()
            sh_path.addRoundedRect(sh_rect, (sh_rect.height()) * 0.5, (sh_rect.height()) * 0.5)
            p.fillPath(sh_path, QColor(0, 0, 0, alpha))

        if active:
            halo_rect = pill.adjusted(-2.5, -2.5, 2.5, 2.5)
            halo_path = QPainterPath()
            halo_path.addRoundedRect(halo_rect, halo_rect.height() * 0.5, halo_rect.height() * 0.5)
            p.fillPath(halo_path, QColor(92, 200, 255, 62 if self._pressed else 34))

        # ── 4. Apple Liquid Glass translucent pill body ───────────────────────
        pill_path = QPainterPath()
        pill_path.addRoundedRect(pill, pill_rx, pill_rx)

        p.save()
        p.setClipPath(pill_path)

        # Translucent glass volume (clear center lets track gradient refract through)
        glass_grad = QLinearGradient(pill.left(), pill.top(), pill.left(), pill.bottom())
        glass_grad.setColorAt(0.0, QColor(255, 255, 255, 118 if active else 96))
        glass_grad.setColorAt(0.36, QColor(220, 238, 255, 42))
        glass_grad.setColorAt(0.75, QColor(165, 208, 255, 30))
        glass_grad.setColorAt(1.0, QColor(215, 236, 255, 84 if active else 68))
        p.fillPath(pill_path, glass_grad)

        # Curved-edge horizontal caustic refraction near left & right capsule ends
        edge_grad = QLinearGradient(pill.left(), cy, pill.right(), cy)
        edge_grad.setColorAt(0.0, QColor(255, 255, 255, 68))
        edge_grad.setColorAt(0.24, QColor(255, 255, 255, 0))
        edge_grad.setColorAt(0.76, QColor(255, 255, 255, 0))
        edge_grad.setColorAt(1.0, QColor(255, 255, 255, 68))
        p.fillPath(pill_path, edge_grad)

        # Glossy upper specular meniscus (curved lens highlight)
        spec_rect = QRectF(
            pill.left() + 2.5,
            pill.top() + 1.4,
            max(4.0, pw - 5.0),
            ph * 0.44,
        )
        spec_path = QPainterPath()
        spec_path.addRoundedRect(spec_rect, spec_rect.height() * 0.5, spec_rect.height() * 0.5)
        spec_grad = QLinearGradient(spec_rect.topLeft(), spec_rect.bottomLeft())
        spec_grad.setColorAt(0.0, QColor(255, 255, 255, 185 if active else 155))
        spec_grad.setColorAt(1.0, QColor(255, 255, 255, 8))
        p.fillPath(spec_path, spec_grad)

        # Faint bottom internal bounce gleam
        inner_rect = pill.adjusted(1.3, 1.3, -1.3, -1.3)
        inner_path = QPainterPath()
        inner_path.addRoundedRect(inner_rect, inner_rect.height() * 0.5, inner_rect.height() * 0.5)
        p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(inner_path)

        p.restore()

        # ── 5. Outer Fresnel glass rim stroke ─────────────────────────────────
        rim_grad = QLinearGradient(pill.topLeft(), pill.bottomRight())
        rim_grad.setColorAt(0.0, QColor(255, 255, 255, 240 if active else 212))
        rim_grad.setColorAt(0.45, QColor(180, 226, 255, 150))
        rim_grad.setColorAt(0.80, QColor(105, 165, 230, 120))
        rim_grad.setColorAt(1.0, QColor(230, 244, 255, 195))
        p.setPen(QPen(rim_grad, 1.5 if active else 1.25))
        p.setBrush(Qt.NoBrush)
        p.drawPath(pill_path)


# ── Interactive crop canvas ───────────────────────────────────────────────────


class ImageCropWidget(QWidget):
    """Image canvas with draggable, 4-corner-resizable crop square and circular guide.

    paintEvent only ever draws the pre-cached QPixmap — no PIL work during drag.
    """

    crop_changed = pyqtSignal(int, int, int)  # x, y, size — original image coords

    def __init__(
        self,
        pil_image: Image.Image,
        display_pm: QPixmap,
        initial_crop: dict | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.iw, self.ih = pil_image.size
        self._display_pm = display_pm

        if initial_crop and all(k in initial_crop for k in ("x", "y", "size")):
            self.crop_x = int(initial_crop["x"])
            self.crop_y = int(initial_crop["y"])
            self.crop_size = int(initial_crop["size"])
        else:
            self.crop_size = min(self.iw, self.ih)
            self.crop_x = (self.iw - self.crop_size) // 2
            self.crop_y = (self.ih - self.crop_size) // 2
        self._clamp()

        # Drag state: None | 'move' | 'tl' | 'tr' | 'bl' | 'br'
        self._drag_mode: str | None = None
        self._hover_zone: str | None = None
        self._drag_origin: QPoint = QPoint()
        self._drag_start: tuple[int, int, int] = (self.crop_x, self.crop_y, self.crop_size)

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(440, 340)

    # ── Coordinate helpers ────────────────────────────────────────────────────

    def _display_params(self) -> tuple[int, int, float, int, int]:
        """(disp_w, disp_h, scale, offset_x, offset_y) to fit image cleanly with 16px margin."""
        pad = 16
        ww = max(1, self.width() - pad * 2)
        wh = max(1, self.height() - pad * 2)
        scale = min(ww / self.iw, wh / self.ih)
        dw, dh = max(1, int(self.iw * scale)), max(1, int(self.ih * scale))
        return dw, dh, scale, pad + (ww - dw) // 2, pad + (wh - dh) // 2

    def _img_to_w(self, ix: int, iy: int) -> tuple[int, int]:
        _, _, scale, ox, oy = self._display_params()
        return int(ix * scale) + ox, int(iy * scale) + oy

    def _clamp(self) -> None:
        min_px = min(MIN_CROP_PX, self.iw, self.ih)
        self.crop_size = max(min_px, min(self.crop_size, self.iw, self.ih))
        self.crop_x = max(0, min(self.crop_x, self.iw - self.crop_size))
        self.crop_y = max(0, min(self.crop_y, self.ih - self.crop_size))

    def get_crop(self) -> dict:
        return {"x": self.crop_x, "y": self.crop_y, "size": self.crop_size}

    def set_crop_size_centered(self, new_size: int) -> None:
        """Resize the crop square around its current center (used by slider)."""
        cx = self.crop_x + self.crop_size // 2
        cy = self.crop_y + self.crop_size // 2
        min_px = min(MIN_CROP_PX, self.iw, self.ih)
        clamped_size = max(min_px, min(new_size, self.iw, self.ih))
        self.crop_size = clamped_size
        self.crop_x = cx - clamped_size // 2
        self.crop_y = cy - clamped_size // 2
        self._clamp()
        self.update()
        self.crop_changed.emit(self.crop_x, self.crop_y, self.crop_size)

    def reset_centered(self) -> None:
        """Expand to max square centered on the image."""
        self.crop_size = min(self.iw, self.ih)
        self.crop_x = (self.iw - self.crop_size) // 2
        self.crop_y = (self.ih - self.crop_size) // 2
        self._clamp()
        self.update()
        self.crop_changed.emit(self.crop_x, self.crop_y, self.crop_size)

    def center_keep_size(self) -> None:
        """Center the crop box without changing its current size."""
        self.crop_x = (self.iw - self.crop_size) // 2
        self.crop_y = (self.ih - self.crop_size) // 2
        self._clamp()
        self.update()
        self.crop_changed.emit(self.crop_x, self.crop_y, self.crop_size)

    # ── Paint — PIL-free ──────────────────────────────────────────────────────

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)

        dw, dh, scale, ox, oy = self._display_params()

        # Subtle checkerboard behind transparent regions
        img_rect = QRect(ox, oy, dw, dh)
        p.fillRect(img_rect, QColor("#1a1e28"))

        # Pre-cached display pixmap
        scaled = self._display_pm.scaled(dw, dh, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        p.drawPixmap(ox, oy, scaled)

        # Crop square in widget coords
        cx, cy = self._img_to_w(self.crop_x, self.crop_y)
        cs = max(2, int(self.crop_size * scale))

        # Outer dark studio scrim around crop square
        outer = QPainterPath()
        outer.addRect(float(ox), float(oy), float(dw), float(dh))
        inner_sq = QPainterPath()
        inner_sq.addRect(float(cx), float(cy), float(cs), float(cs))
        p.fillPath(outer.subtracted(inner_sq), QColor(7, 9, 13, 175))

        # Subtle corner mask between crop square and KDE's inscribed circle
        inner_circle = QPainterPath()
        inner_circle.addEllipse(float(cx), float(cy), float(cs), float(cs))
        p.fillPath(inner_sq.subtracted(inner_circle), QColor(7, 9, 13, 72))

        # Dashed circular avatar guide inside the square
        circle_pen = QPen(QColor(92, 200, 255, 135 if self._drag_mode else 95), 1.25, Qt.DashLine)
        p.setPen(circle_pen)
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(cx, cy, cs, cs)

        # Rule-of-thirds gridlines
        third = cs / 3.0
        p.setPen(QPen(QColor(255, 255, 255, 58 if self._drag_mode else 36), 1))
        for i in (1, 2):
            p.drawLine(int(cx + third * i), cy, int(cx + third * i), cy + cs)
            p.drawLine(cx, int(cy + third * i), cx + cs, int(cy + third * i))

        # Subtle center crosshair while dragging or resizing
        if self._drag_mode is not None:
            mx, my = cx + cs // 2, cy + cs // 2
            p.setPen(QPen(QColor(92, 200, 255, 180), 1.5))
            p.drawLine(mx - 6, my, mx + 6, my)
            p.drawLine(mx, my - 6, mx, my + 6)

        # Crop square border
        border_col = QColor("#5cc8ff") if self._drag_mode else QColor(240, 244, 252, 210)
        p.setPen(QPen(border_col, 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawRect(cx, cy, cs, cs)

        # Crisp L-shaped corner handles on all 4 corners
        arm = min(HANDLE_ARM, max(6, cs // 5))
        for corner, sx, sy, dx, dy in (
            ("tl", cx, cy, 1, 1),
            ("tr", cx + cs, cy, -1, 1),
            ("bl", cx, cy + cs, 1, -1),
            ("br", cx + cs, cy + cs, -1, -1),
        ):
            active = self._drag_mode == corner or self._hover_zone == corner
            col = QColor("#5cc8ff") if active else QColor("#ffffff")
            p.setPen(QPen(col, 3.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawLine(sx, sy, sx + dx * arm, sy)
            p.drawLine(sx, sy, sx, sy + dy * arm)

        # Floating dimension pill below (or inside bottom of) crop box
        label_txt = f"{self.crop_size} × {self.crop_size} px"
        pill_font = QFont()
        pill_font.setPointSize(9)
        pill_font.setBold(True)
        p.setFont(pill_font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(label_txt) + 16
        th = fm.height() + 8
        px = max(ox + 4, min(cx + (cs - tw) // 2, ox + dw - tw - 4))
        py = cy + cs + 8 if (cy + cs + th + 10) <= (oy + dh) else max(oy + 4, cy + cs - th - 8)
        pill_rect = QRect(px, py, tw, th)
        p.setPen(QPen(QColor(61, 174, 233, 140) if self._drag_mode else QColor(255, 255, 255, 45), 1))
        p.setBrush(QColor(15, 18, 25, 215))
        p.drawRoundedRect(pill_rect, 6, 6)
        p.setPen(QColor("#e8eef8"))
        p.drawText(pill_rect, Qt.AlignCenter, label_txt)

    # ── Hit tests ─────────────────────────────────────────────────────────────

    def _hit_zone(self, wx: int, wy: int) -> str | None:
        cx, cy = self._img_to_w(self.crop_x, self.crop_y)
        _, _, scale, _, _ = self._display_params()
        cs = max(2, int(self.crop_size * scale))
        corners = (
            ("tl", cx, cy),
            ("tr", cx + cs, cy),
            ("bl", cx, cy + cs),
            ("br", cx + cs, cy + cs),
        )
        for name, hx, hy in corners:
            if abs(wx - hx) <= HANDLE_HIT and abs(wy - hy) <= HANDLE_HIT:
                return name
        if cx <= wx <= cx + cs and cy <= wy <= cy + cs:
            return "move"
        return None

    # ── Mouse events ──────────────────────────────────────────────────────────

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.pos()
            zone = self._hit_zone(pos.x(), pos.y())
            if zone is None:
                return
            self._drag_mode = zone
            self._drag_origin = pos
            self._drag_start = (self.crop_x, self.crop_y, self.crop_size)
            self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.pos()
        zone = self._drag_mode or self._hit_zone(pos.x(), pos.y())
        if zone != self._hover_zone and self._drag_mode is None:
            self._hover_zone = zone
            self.update()

        if zone in ("tl", "br"):
            self.setCursor(Qt.SizeFDiagCursor)
        elif zone in ("tr", "bl"):
            self.setCursor(Qt.SizeBDiagCursor)
        elif zone == "move":
            self.setCursor(Qt.SizeAllCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

        if self._drag_mode is None:
            return

        _, _, scale, _, _ = self._display_params()
        dx = (pos.x() - self._drag_origin.x()) / scale
        dy = (pos.y() - self._drag_origin.y()) / scale
        sx, sy, ss = self._drag_start
        min_px = min(MIN_CROP_PX, self.iw, self.ih)

        if self._drag_mode == "move":
            self.crop_x = int(sx + dx)
            self.crop_y = int(sy + dy)
        elif self._drag_mode == "br":
            delta = _corner_delta(dx, dy)
            max_s = min(self.iw - sx, self.ih - sy)
            self.crop_x, self.crop_y = sx, sy
            self.crop_size = max(min_px, min(int(ss + delta), max_s))
        elif self._drag_mode == "tl":
            delta = _corner_delta(-dx, -dy)
            rx, by = sx + ss, sy + ss
            max_s = min(rx, by)
            new_s = max(min_px, min(int(ss + delta), max_s))
            self.crop_size = new_s
            self.crop_x = rx - new_s
            self.crop_y = by - new_s
        elif self._drag_mode == "tr":
            delta = _corner_delta(dx, -dy)
            by = sy + ss
            max_s = min(self.iw - sx, by)
            new_s = max(min_px, min(int(ss + delta), max_s))
            self.crop_size = new_s
            self.crop_x = sx
            self.crop_y = by - new_s
        elif self._drag_mode == "bl":
            delta = _corner_delta(-dx, dy)
            rx = sx + ss
            max_s = min(rx, self.ih - sy)
            new_s = max(min_px, min(int(ss + delta), max_s))
            self.crop_size = new_s
            self.crop_x = rx - new_s
            self.crop_y = sy

        self._clamp()
        self.update()
        self.crop_changed.emit(self.crop_x, self.crop_y, self.crop_size)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._drag_mode is not None:
            self._drag_mode = None
            self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        step = max(4, self.crop_size // 20)
        new_size = self.crop_size + (step if event.angleDelta().y() > 0 else -step)
        self.set_crop_size_centered(new_size)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        step = 10 if (event.modifiers() & Qt.ShiftModifier) else 1
        k = event.key()
        if k == Qt.Key_Left:
            self.crop_x = max(0, self.crop_x - step)
        elif k == Qt.Key_Right:
            self.crop_x = min(self.iw - self.crop_size, self.crop_x + step)
        elif k == Qt.Key_Up:
            self.crop_y = max(0, self.crop_y - step)
        elif k == Qt.Key_Down:
            self.crop_y = min(self.ih - self.crop_size, self.crop_y + step)
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.set_crop_size_centered(self.crop_size + step * 4)
            return
        elif k == Qt.Key_Minus:
            self.set_crop_size_centered(self.crop_size - step * 4)
            return
        else:
            event.ignore()
            super().keyPressEvent(event)
            return
        self._clamp()
        self.update()
        self.crop_changed.emit(self.crop_x, self.crop_y, self.crop_size)


# ── Main window ───────────────────────────────────────────────────────────────


class CropEditorWindow(QMainWindow):
    """Main dark-studio crop editor window.

    result_crop is set on Save.
    _quit is set True when user clicks Quit (vs. Skip/close which leaves it False).
    """

    def __init__(
        self,
        image_path: str,
        initial_crop: dict | None = None,
        progress: tuple[int, int] | None = None,
    ) -> None:
        super().__init__()
        self.result_crop: dict | None = None
        self._quit: bool = False
        self.image_path = image_path
        self._progress = progress

        try:
            pil_image = Image.open(image_path)
            if pil_image.width < 64 or pil_image.height < 64:
                QMessageBox.warning(
                    self,
                    "Small Image",
                    f"Image is {pil_image.width}×{pil_image.height} px.\n"
                    "It will be upscaled — quality may be reduced.",
                )
            self.pil_image = pil_image
        except Exception as exc:
            QMessageBox.critical(self, "Cannot open image", str(exc))
            self.close()
            return

        # ── Pre-compute display pixmap (once; never rebuilt during drag) ──────
        iw, ih = pil_image.size
        if max(iw, ih) > _MAX_DISPLAY_PX:
            r = _MAX_DISPLAY_PX / max(iw, ih)
            dp_w, dp_h = int(iw * r), int(ih * r)
            display_pil = pil_image.convert("RGBA").resize((dp_w, dp_h), Image.LANCZOS)
        else:
            display_pil = pil_image.convert("RGBA")
        self._display_pm = _pil_to_pixmap(display_pil)

        # ── Pre-compute fast preview source (small PIL for cheap cropping) ────
        if max(iw, ih) > _MAX_PREVIEW_SRC_PX:
            r = _MAX_PREVIEW_SRC_PX / max(iw, ih)
            pw, ph = int(iw * r), int(ih * r)
            self._fast_src = pil_image.convert("RGBA").resize((pw, ph), Image.BILINEAR)
            self._fast_scale = r
        else:
            self._fast_src = pil_image.convert("RGBA")
            self._fast_scale = 1.0

        self.setStyleSheet(_STUDIO_QSS)
        title_suffix = f" ({progress[0]}/{progress[1]})" if progress else ""
        self.setWindowTitle(f"KDAM Studio — {Path(image_path).name}{title_suffix}")
        self.setMinimumSize(860, 620)
        self.resize(980, 680)
        self._build_ui(initial_crop)

    def _build_ui(self, initial_crop: dict | None) -> None:
        root = QWidget()
        root.setObjectName("rootContainer")
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(12)

        # ── Top header bar ────────────────────────────────────────────────────
        header = QFrame()
        header.setObjectName("headerBar")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(14, 9, 14, 9)
        hl.setSpacing(10)

        p_obj = Path(self.image_path)
        title_lbl = QLabel(p_obj.name)
        title_lbl.setObjectName("fileTitle")
        title_lbl.setToolTip(str(p_obj))
        hl.addWidget(title_lbl)

        iw, ih = self.pil_image.size
        dims_badge = QLabel(f"{iw} × {ih} px")
        dims_badge.setObjectName("metaBadge")
        hl.addWidget(dims_badge)

        hl.addStretch()

        if self._progress is not None:
            idx, total = self._progress
            prog_badge = QLabel(f"Image {idx} of {total}")
            prog_badge.setObjectName("progressBadge")
            hl.addWidget(prog_badge)

        outer.addWidget(header)

        # ── Main split workspace: Canvas (left) + Studio Sidebar (right) ──────
        body = QHBoxLayout()
        body.setSpacing(12)

        canvas_frame = QFrame()
        canvas_frame.setObjectName("canvasFrame")
        cf_layout = QVBoxLayout(canvas_frame)
        cf_layout.setContentsMargins(6, 6, 6, 6)
        self.crop_widget = ImageCropWidget(self.pil_image, self._display_pm, initial_crop)
        self.crop_widget.crop_changed.connect(self._on_crop_changed)
        cf_layout.addWidget(self.crop_widget)
        body.addWidget(canvas_frame, stretch=1)

        # ── Right Studio Sidebar ──────────────────────────────────────────────
        sidebar = QFrame()
        sidebar.setObjectName("sidebarCard")
        sidebar.setFixedWidth(268)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(12, 12, 12, 12)
        sb.setSpacing(10)

        # Preview Card
        preview_card = QFrame()
        preview_card.setObjectName("innerPanel")
        pc = QVBoxLayout(preview_card)
        pc.setContentsMargins(12, 10, 12, 10)
        pc.setSpacing(8)

        lbl = QLabel("LOCK SCREEN PREVIEW")
        lbl.setObjectName("sectionLabel")
        lbl.setAlignment(Qt.AlignCenter)
        pc.addWidget(lbl)

        self.preview = CirclePreview(self._fast_src, self._fast_scale, PREVIEW_SIZE)
        pw = QWidget()
        pw.setFixedHeight(self.preview.height())
        pl = QHBoxLayout(pw)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addStretch()
        pl.addWidget(self.preview)
        pl.addStretch()
        pc.addWidget(pw)

        self.coord_label = QLabel()
        self.coord_label.setObjectName("coordPill")
        self.coord_label.setAlignment(Qt.AlignCenter)
        pc.addWidget(self.coord_label)
        sb.addWidget(preview_card)

        # Crop Size Slider + Quick Alignment Card
        ctrl_card = QFrame()
        ctrl_card.setObjectName("innerPanel")
        cc = QVBoxLayout(ctrl_card)
        cc.setContentsMargins(12, 10, 12, 10)
        cc.setSpacing(8)

        size_hdr = QLabel("CROP FRAME")
        size_hdr.setObjectName("sectionLabel")
        cc.addWidget(size_hdr)

        min_px = min(MIN_CROP_PX, iw, ih)
        max_px = max(min_px, min(iw, ih))
        self.size_slider = LiquidGlassSlider()
        self.size_slider.setRange(min_px, max_px)
        self.size_slider.setValue(self.crop_widget.crop_size, animate=False)
        self.size_slider.setToolTip("Adjust square crop size")
        self.size_slider.valueChanged.connect(self._on_slider_changed)
        cc.addWidget(self.size_slider)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        center_btn = QPushButton("⌖  Center")
        center_btn.setToolTip("Center the crop frame while keeping its current size")
        center_btn.clicked.connect(self.crop_widget.center_keep_size)
        quick_row.addWidget(center_btn)

        reset_btn = QPushButton("⤢  Max Fit")
        reset_btn.setToolTip("Expand and re-center the crop frame to maximum square")
        reset_btn.clicked.connect(self.crop_widget.reset_centered)
        quick_row.addWidget(reset_btn)
        cc.addLayout(quick_row)
        sb.addWidget(ctrl_card)

        # Shortcuts card
        help_card = QFrame()
        help_card.setObjectName("innerPanel")
        hc = QVBoxLayout(help_card)
        hc.setContentsMargins(12, 9, 12, 9)
        hc.setSpacing(4)
        help_hdr = QLabel("CONTROLS")
        help_hdr.setObjectName("sectionLabel")
        hc.addWidget(help_hdr)
        help_lbl = QLabel(
            "Drag box → move  •  Corners → resize<br>"
            "Scroll / + − → zoom  •  Arrows → nudge<br>"
            "Enter → save  •  Esc → skip"
        )
        help_lbl.setObjectName("shortcutText")
        help_lbl.setWordWrap(True)
        hc.addWidget(help_lbl)
        sb.addWidget(help_card)

        sb.addStretch()

        # Primary & secondary actions
        save_btn = QPushButton("✓  Save Crop")
        save_btn.setObjectName("saveBtn")
        save_btn.setDefault(True)
        save_btn.setToolTip("Save this crop and continue (Enter)")
        save_btn.clicked.connect(self._save)
        sb.addWidget(save_btn)

        sec_row = QHBoxLayout()
        sec_row.setSpacing(8)
        skip_btn = QPushButton("→  Skip")
        skip_btn.setToolTip("Skip this image and keep it unconfigured (Esc)")
        skip_btn.clicked.connect(self._skip)
        sec_row.addWidget(skip_btn, stretch=1)

        quit_btn = QPushButton("✕  Quit")
        quit_btn.setObjectName("quitBtn")
        quit_btn.setToolTip("Stop batch configuration and exit")
        quit_btn.clicked.connect(self._quit_editor)
        sec_row.addWidget(quit_btn, stretch=1)
        sb.addLayout(sec_row)

        body.addWidget(sidebar)
        outer.addLayout(body, stretch=1)

        # Trigger initial preview + slider sync (snap pill without opening glide)
        self._on_crop_changed(
            self.crop_widget.crop_x,
            self.crop_widget.crop_y,
            self.crop_widget.crop_size,
        )
        self.size_slider.snap_visual()

    def _on_slider_changed(self, value: int) -> None:
        if value != self.crop_widget.crop_size:
            self.crop_widget.set_crop_size_centered(value)

    def _on_crop_changed(self, x: int, y: int, size: int) -> None:
        self.preview.update_crop({"x": x, "y": y, "size": size})
        self.coord_label.setText(f"x={x}  y={y}  •  {size}×{size} px")
        if hasattr(self, "size_slider") and self.size_slider.value() != size:
            self.size_slider.blockSignals(True)
            self.size_slider.setValue(size, animate=True)
            self.size_slider.blockSignals(False)

    def _save(self) -> None:
        self.result_crop = self.crop_widget.get_crop()
        self.close()

    def _reset_crop(self) -> None:
        """Re-centre and maximize the crop square (kept for compatibility)."""
        self.crop_widget.reset_centered()

    def _skip(self) -> None:
        """Skip this image — result_crop stays None, _quit stays False."""
        self.close()

    def _quit_editor(self) -> None:
        """Signal the caller to stop configure-all."""
        self._quit = True
        self.close()

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802
        if event is None:
            return
        k = event.key()
        if k in (Qt.Key_Return, Qt.Key_Enter):
            self._save()
        elif k == Qt.Key_Escape:
            self._skip()
        else:
            super().keyPressEvent(event)


# ── Public API ────────────────────────────────────────────────────────────────

_msg_handler_installed = False


def open_crop_editor(
    image_path: str,
    initial_crop: dict | None = None,
    progress: tuple[int, int] | None = None,
) -> dict[str, int] | EditorQuit | None:
    """Open the crop editor and block until the user saves, skips, or quits.

    Returns:
        dict {x, y, size}  — user saved a crop (use as CropInfo kwargs)
        None               — user skipped (closed window or clicked Skip)
        EDITOR_QUIT        — user clicked Quit (caller should stop configure-all)

    Callers must check ``result is EDITOR_QUIT`` before treating None as skip.
    Safe to call multiple times in the same process.
    """  # type: ignore[return]  # EDITOR_QUIT is an object(), not Optional[Dict]; typed loosely for callers
    global _msg_handler_installed

    # MUST be installed before QApplication() — the font warnings fire during
    # app construction, so installing after is too late.
    if not _msg_handler_installed:
        from PyQt5.QtCore import qInstallMessageHandler

        qInstallMessageHandler(_qt_msg_handler)  # type: ignore[arg-type]
        _msg_handler_installed = True

    app = QApplication.instance() or QApplication(sys.argv)

    window = CropEditorWindow(image_path, initial_crop, progress=progress)
    from PyQt5.QtCore import Qt

    window.destroyed.connect(app.quit, Qt.UniqueConnection)  # type: ignore[attr-defined,call-arg]
    window.show()
    app.exec_()

    if window._quit:
        return EDITOR_QUIT
    return window.result_crop
