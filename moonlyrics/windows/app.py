"""Configure and launch the MoonLyrics desktop application."""

import argparse
import ctypes as C
from ctypes import wintypes as W
import json
import logging
import os
from pathlib import Path
import sys

from PyQt6.QtGui import QFont, QSurfaceFormat
from PyQt6.QtWidgets import QApplication, QMessageBox

from .. import windows
from ..i18n import translate, translate_message
from ..styles import DEFAULTS, normalized
from . import system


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
    logging.basicConfig(filename=windows.APP_DIR / "MoonLyrics.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
    windows.LOG.info("Starting MoonLyrics; frozen=%s", getattr(sys, "frozen", False))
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
    settings = dict(DEFAULTS)
    if not args.self_test:
        for directory in dict.fromkeys((windows.APP_DIR, windows.PREFERRED_APP_DIR, windows.LEGACY_DIR)):
            try:
                settings = normalized(json.loads((directory / "settings.json").read_text(encoding="utf-8")))
                break
            except (OSError, ValueError, TypeError):
                continue
    try:
        control = windows.Controls(settings, save=not args.self_test, media=not args.self_test)
        if args.self_test:
            return windows.self_test(app, control, args.report, args.preview)
        control.show(); control.glass.show()
        return app.exec()
    except Exception as exc:
        windows.LOG.exception("Startup failed")
        if not args.self_test: QMessageBox.critical(None, translate(settings["language"], "MoonLyrics 无法启动"), translate_message(settings["language"], str(exc)))
        return 1
