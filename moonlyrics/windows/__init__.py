"""Windows desktop components and the original imports and patch points for callers."""

# The implementation reads patchable dependencies here at call time.
import argparse
import ctypes as C
from ctypes import wintypes as W
import json
import logging
import math
import os
from pathlib import Path
import statistics
import struct
import sys
import time
import winreg

from PyQt6.QtCore import QEvent, QEasingCurve, QPoint, QRectF, QSize, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QPainter, QSurfaceFormat, QVector2D, QVector4D
from PyQt6.QtOpenGL import (QOpenGLBuffer, QOpenGLFramebufferObject,
                           QOpenGLShader, QOpenGLShaderProgram,
                           QOpenGLTimerQuery, QOpenGLVertexArrayObject)
from PyQt6.QtOpenGLWidgets import QOpenGLWidget
from PyQt6.QtWidgets import (QApplication, QComboBox, QFontComboBox, QGraphicsOpacityEffect, QGridLayout,
                            QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton,
                            QSizePolicy, QSlider, QToolButton, QToolTip, QVBoxLayout, QWidget)

from ..styles import DEFAULTS, LIMITS, PRESETS, APPEARANCE_MODES, LYRIC_SOURCES, FPS_OPTIONS, normalized, lyric_offset_seconds
from ..glass_material import GLASS, LENS, background_tone, sample_background
from .. import __version__
from ..i18n import LANGUAGES, TEXTS, translate, translate_message
from ..playback import LyricClock, PlaybackSnapshot, STATUS_LABELS, format_time
from ..windows_media import AppleMusicReader, media_probe
from ..lyrics import Lyrics, LyricLine, Track, lyrics_probe, normalize
from ..lyrics_worker import LyricsWorker
from ..lyric_paint import load_bundled_font, lyric_font, lyric_layer, lyric_pan
from ..settings_ui import SettingsWindow, application_icon, media_icon
from ..settings_content import build_settings, SHORT_MODES, POSITION_LABELS
from ..settings_icons import settings_icon
from ..windows_capture import DesktopRegion, api, client_origin
from ..storage import application_directory, data_directory

from .app import main
from .controls import Controls
from .glass_view import BLUR, VERTEX, GlassView
from .glass_window import GlassWindow
from .self_test import self_test
from .system import (
    APP_DIR, LEGACY_DIR, LOG, PREFERRED_APP_DIR, MemoryCounters, Usage,
    get_affinity, get_window, get_window_long, kernel32, memory_info, process_handle,
    process_times, psapi, set_affinity, set_window_pos, system_is_dark, user32, window_attribute,
)
