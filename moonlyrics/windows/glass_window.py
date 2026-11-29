"""Native desktop lyric overlay, capture scheduling, and window interaction."""

import ctypes as C
from ctypes import wintypes as W

from PyQt6.QtCore import QEasingCurve, QEvent, QSize, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt6.QtWidgets import QApplication, QGraphicsOpacityEffect, QHBoxLayout, QToolButton, QVBoxLayout, QWidget

from .. import windows
from ..settings_ui import media_icon


class GlassWindow(QWidget):
    settings_requested = pyqtSignal()
    failed = pyqtSignal(str)
    capture_status_changed = pyqtSignal(bool)
    media_command = pyqtSignal(str)
    position_changed = pyqtSignal(int, int)

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.setWindowTitle("MoonLyrics · 月光歌词")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window |
                            Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.capture = windows.DesktopRegion()
        self.view = windows.GlassView(settings, self.capture, self)
        self.view.failed.connect(self.fail)
        layout = QVBoxLayout(self); layout.setContentsMargins(0, 0, 0, 0); layout.addWidget(self.view)
        self.timer = QTimer(self); self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.refresh)
        self.move_refresh = QTimer(self)
        self.move_refresh.setSingleShot(True)
        self.move_refresh.timeout.connect(lambda: self.refresh(moving=True))
        self.paused = False
        self.retry_delay = 0
        self.capture_needs_reset = False
        self.drag_anchor = None
        self.playback_active = False
        self.background_changed_at = windows.time.monotonic()
        self.transport = QWidget(self)
        self.transport.setObjectName("lyricTransport")
        self.transport.installEventFilter(self)
        self.transport.setFixedWidth(136)
        self.transport.setCursor(Qt.CursorShape.ArrowCursor)
        self.transport.setStyleSheet("""
            QWidget#lyricTransport { background: transparent; border: none; }
            QToolButton { background: transparent; border: none; border-radius: 10px; }
            QToolButton:hover { background: rgba(220,237,255,35); }
            QToolButton:pressed { background: rgba(220,237,255,60); }
        """)
        # The full-frame renderer supplies the only glass surface and outer corner clip.
        self.transport_divider = QWidget(self.transport)
        self.transport_divider.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.transport_divider.setStyleSheet("background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 rgba(240,248,255,0), stop:0.5 rgba(240,248,255,60), stop:1 rgba(240,248,255,0));")
        buttons = QHBoxLayout(self.transport); buttons.setContentsMargins(10, 0, 10, 0); buttons.setSpacing(4)
        self.media_dark = False
        self.media_icons = {name: media_icon(name) for name in ("previous", "play", "pause", "next")}
        self.media_buttons = {}
        for action in ("previous", "toggle", "next"):
            button = QToolButton(self.transport)
            button.installEventFilter(self)
            button.setIcon(self.media_icons["play" if action == "toggle" else action])
            button.setIconSize(QSize(20, 20)); button.setFixedSize(36, 36)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setEnabled(False)
            button.clicked.connect(lambda checked=False, name=action: self.media_command.emit(name))
            self.media_buttons[action] = button
            buttons.addWidget(button)
        self.transport_effect = QGraphicsOpacityEffect(self.transport)
        self.transport_effect.setOpacity(0.)
        self.transport.setGraphicsEffect(self.transport_effect)
        self.transport.hide()
        self.transport_animation = QVariantAnimation(self)
        self.transport_animation.setDuration(180)
        self.transport_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self.transport_animation.valueChanged.connect(self.animate_transport)
        self.transport_animation.finished.connect(self.transport_finished)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.resize(settings["width"], settings["height"])

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "move_refresh") and not self.paused and not self.retry_delay:
            self.move_refresh.start(0)

    def fit_position(self, x, y, bounds):
        self.resize(min(self.settings["width"], bounds.width()), min(self.settings["height"], bounds.height()))
        self.move(max(bounds.left(), min(x, bounds.right() - self.width() + 1)),
                  max(bounds.top(), min(y, bounds.bottom() - self.height() + 1)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "transport"):
            self.transport.setGeometry(self.width() - self.transport.width(), 0, self.transport.width(), self.height())
            self.transport_divider.setGeometry(0, (self.height() - 44) // 2, 1, 44)

    def animate_transport(self, value):
        self.transport_effect.setOpacity(float(value))
        self.view.control_space = round(self.transport.width() * float(value))
        self.view.update()

    def transport_finished(self):
        if self.transport_effect.opacity() == 0:
            self.transport.hide()

    def reveal_transport(self, visible):
        visible = visible and self.drag_anchor is None
        self.transport_animation.stop()
        self.transport.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not visible)
        if visible:
            self.transport.show(); self.transport.raise_()
        self.transport_animation.setStartValue(self.transport_effect.opacity())
        self.transport_animation.setEndValue(1. if visible else 0.)
        self.transport_animation.start()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.reveal_transport(True)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.reveal_transport(False)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self.protect)

    def protect(self):
        value = W.DWORD()
        hwnd = int(self.winId())
        if (not windows.set_affinity(hwnd, 0) or not windows.get_affinity(hwnd, C.byref(value))
                or value.value != 0):
            self.fail("无法启用可捕获的歌词窗口，请重新打开 MoonLyrics。")
            return
        self.ensure_topmost(force=True)
        if not self.paused:
            self.timer.start(self.retry_delay or self.refresh_interval())
        windows.LOG.info("Lyric window is capturable; backdrop uses a local exclusion filter; HWND=%s", hwnd)

    def ensure_topmost(self, *, force=False):
        if not self.isVisible() or self.isMinimized():
            return False
        hwnd = int(self.winId())
        was_topmost = bool(windows.get_window_long(hwnd, -20) & 0x8)
        ordinary_above = None
        if was_topmost and not force:
            # A surviving TOPMOST flag can disagree with the actual native Z-order.
            above = windows.get_window(hwnd, 3)  # GW_HWNDPREV
            seen = set()
            for _ in range(1024):
                if not above or above in seen:
                    break
                seen.add(above)
                style = windows.get_window_long(above, -16)
                if (style & 0x30000000 == 0x10000000  # visible, not minimized
                        and not windows.get_window_long(above, -20) & 0x8):
                    cloaked = W.DWORD()
                    if windows.window_attribute(above, 14, C.byref(cloaked), C.sizeof(cloaked)) >= 0 and not cloaked.value:
                        ordinary_above = above
                        break
                above = windows.get_window(above, 3)
            if ordinary_above is None:
                return True
        # Reassert native Z-order without recreating the window or taking keyboard focus.
        flags = 0x0001 | 0x0002 | 0x0010 | 0x0200  # NOSIZE | NOMOVE | NOACTIVATE | NOOWNERZORDER
        if not windows.set_window_pos(hwnd, -1, 0, 0, 0, 0, flags):
            windows.LOG.warning("Could not restore lyric topmost; HWND=%s error=%s", hwnd, C.get_last_error())
            return False
        windows.LOG.info("Restored lyric topmost; HWND=%s previous_topmost=%s force=%s ordinary_above=%s",
                 hwnd, was_topmost, force, ordinary_above)
        return True

    def refresh_interval(self):
        recent = windows.time.monotonic()-self.background_changed_at < .75
        limit = self.settings["fps"]
        rate = limit if recent or self.drag_anchor is not None else min(limit, 30 if self.playback_active else 15)
        return round(1000/rate)

    def update_refresh_schedule(self, *, wake=False):
        if wake:
            self.background_changed_at = windows.time.monotonic()
        if self.paused or self.retry_delay or not self.isVisible():
            return
        interval = self.refresh_interval()
        if not self.timer.isActive() or self.timer.interval() != interval:
            self.timer.start(interval)

    def refresh(self, *, moving=False):
        if self.paused or self.isMinimized() or not self.isVisible():
            return
        try:
            if self.capture_needs_reset:
                self.capture.reset()
                self.capture_needs_reset = False
                self.timer.start(round(1000 / self.settings["fps"]))
            fresh = self.view.take_frame(refresh=False) if moving else self.view.take_frame()
            if self.view.background_changed:
                self.background_changed_at = windows.time.monotonic()
            if not moving:
                self.update_refresh_schedule()
            if fresh is False:
                if moving:
                    self.view.update()
                return
        except OSError:
            self.view.new_frame = False
            self.capture_needs_reset = True
            if not self.retry_delay:
                windows.LOG.exception("Desktop capture unavailable; scheduling automatic recovery")
                self.capture_status_changed.emit(True)
            self.retry_delay = min(5000, self.retry_delay * 2 or 1000)
            self.timer.start(self.retry_delay)
        except Exception as exc:
            windows.LOG.exception("Desktop region capture failed")
            self.fail(str(exc))
        else:
            if self.retry_delay:
                self.retry_delay = 0
                windows.LOG.info("Desktop capture recovered after rebuilding native resources")
                self.capture_status_changed.emit(False)
                self.update_refresh_schedule(wake=True)

    def fail(self, message):
        self.paused = True
        self.retry_delay = 0
        self.timer.stop()
        self.failed.emit(message)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.RightButton:
            self.settings_requested.emit()
            return True
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.settings_requested.emit()
            event.accept()
            return
        if self.transport.isVisible() and self.transport.geometry().contains(event.position().toPoint()):
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_anchor = event.globalPosition().toPoint()
            self.drag_start = self.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.reveal_transport(False)
            self.refresh()

    def mouseMoveEvent(self, event):
        if self.drag_anchor is not None:
            desired = self.drag_start + event.globalPosition().toPoint() - self.drag_anchor
            screen = QApplication.screenAt(event.globalPosition().toPoint()) or self.screen()
            self.fit_position(desired.x(), desired.y(), screen.availableGeometry())

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.accept()
            return
        moved = self.drag_anchor is not None and self.pos() != self.drag_start
        self.drag_anchor = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.reveal_transport(self.underMouse())
        self.refresh()
        if moved:
            self.position_changed.emit(self.x(), self.y())

    def closeEvent(self, event):
        self.transport_animation.stop()
        self.timer.stop(); self.move_refresh.stop(); self.view.shutdown(); self.capture.close()
        super().closeEvent(event)
