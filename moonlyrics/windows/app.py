"""Configure and launch the MoonLyrics desktop application."""

import argparse
import ctypes as C
from ctypes import wintypes as W
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys

from PyQt6.QtGui import QFont, QSurfaceFormat
from PyQt6.QtWidgets import QApplication, QMessageBox

from .. import windows
from ..i18n import translate, translate_message
from ..styles import DEFAULTS, normalized
from . import system
from .single_instance import SingleInstance


def configure_logging(directory):
    path = directory / "MoonLyrics.log"
    for handler in windows.LOG.handlers[:]:
        if handler.name == "MoonLyrics.file":
            if handler.baseFilename == str(path.resolve()):
                return
            windows.LOG.removeHandler(handler)
            handler.close()
    handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.set_name("MoonLyrics.file")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    windows.LOG.setLevel(logging.INFO)
    windows.LOG.addHandler(handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--media-probe", action="store_true")
    parser.add_argument("--lyrics-probe", nargs=3, metavar=("TITLE", "ARTIST", "SECONDS"))
    parser.add_argument("--lyrics-album", default="", help=argparse.SUPPRESS)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--startup-probe", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    application_base = windows.application_directory(sys.executable, Path(__file__).resolve().parents[2],
        frozen=getattr(sys, "frozen", False), launcher_directory=os.environ.get("MOONLYRICS_LAUNCHER_DIRECTORY"))
    try:
        windows.APP_DIR = system.APP_DIR = windows.data_directory(windows.PREFERRED_APP_DIR, application_base)
    except OSError:
        message_box = windows.api(windows.user32, "MessageBoxW", C.c_int, W.HWND, W.LPCWSTR, W.LPCWSTR, W.UINT)
        message_box(None, "MoonLyrics 无法写入数据目录，请解压到可写文件夹后重试。\n"
                         "MoonLyrics cannot write its data folder. Extract it to a writable folder and try again.",
                    "MoonLyrics", 0x10)
        return 1
    if args.startup_probe:
        assets = Path(__file__).resolve().parents[2] / "assets"
        files = ("moonlyrics-icon.ico", "NotoSansSC-Black.otf", "Glasswork-LICENSE.txt", "Atrium-LICENSE.txt")
        args.startup_probe.write_text(json.dumps(dict(
            ok=all((assets / name).is_file() for name in files), version=windows.__version__,
            executable=sys.executable, application_directory=str(application_base), data_directory=str(windows.APP_DIR),
            bundled_assets=all((assets / name).is_file() for name in files)), ensure_ascii=False), encoding="utf-8")
        return 0
    try:
        windows.user32.SetProcessDpiAwarenessContext(C.c_void_p(-4))
    except AttributeError:
        pass
    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3); fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setAlphaBufferSize(8); fmt.setDepthBufferSize(0); fmt.setStencilBufferSize(0); fmt.setSamples(0)
    fmt.setSwapInterval(0); QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication(sys.argv[:1])
    instance = None
    try:
        if not (args.self_test or args.media_probe or args.lyrics_probe):
            try:
                instance = SingleInstance(windows.APP_DIR)
                if not instance.start():
                    return 0
            except OSError:
                windows.LOG.exception("Single-instance startup failed")
                language = load_settings()["language"]
                QMessageBox.critical(None, translate(language, "MoonLyrics 无法启动"),
                                     translate(language, "无法与 MoonLyrics 建立本地通信，请重试。"))
                return 1
        configure_logging(windows.APP_DIR)
        windows.LOG.info("Starting MoonLyrics; frozen=%s", getattr(sys, "frozen", False))
        return run(app, args, instance)
    except Exception as exc:
        windows.LOG.exception("Startup failed")
        if not args.self_test:
            QMessageBox.critical(None, translate(DEFAULTS["language"], "MoonLyrics 无法启动"),
                                 translate_message(DEFAULTS["language"], str(exc)))
        return 1
    finally:
        if instance is not None:
            instance.close()


def load_settings():
    for directory in dict.fromkeys((windows.APP_DIR, windows.PREFERRED_APP_DIR, windows.LEGACY_DIR)):
        try:
            return normalized(json.loads((directory / "settings.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            continue
    return dict(DEFAULTS)


def run(app, args, instance):
    if windows.load_bundled_font() < 0:
        windows.LOG.warning("Bundled Noto Sans SC Black unavailable; using installed/system fonts")
    app.setApplicationName("MoonLyrics")
    app.setWindowIcon(windows.application_icon())
    app_id = windows.api(C.WinDLL("shell32"), "SetCurrentProcessExplicitAppUserModelID", C.c_long, W.LPCWSTR)
    app_id("mooneverun.MoonLyrics")
    app.setStyle("Fusion"); app.setFont(QFont("Microsoft YaHei UI", 10))
    if args.media_probe:
        return windows.media_probe(app, args.report)
    if args.lyrics_probe:
        return windows.lyrics_probe(args.lyrics_probe, args.report, args.lyrics_album, windows.APP_DIR / "cache" / "lyrics")
    settings = dict(DEFAULTS) if args.self_test else load_settings()
    try:
        control = windows.Controls(settings, save=not args.self_test, media=not args.self_test)
        if args.self_test:
            return windows.self_test(app, control, args.report, args.preview)
        instance.show_settings.connect(control.restore_settings)
        control.show(); control.glass.show()
        return app.exec()
    except Exception as exc:
        windows.LOG.exception("Startup failed")
        if not args.self_test: QMessageBox.critical(None, translate(settings["language"], "MoonLyrics 无法启动"), translate_message(settings["language"], str(exc)))
        return 1
