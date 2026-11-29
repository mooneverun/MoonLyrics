"""End-to-end diagnostics for the native overlay, playback, and settings."""

import ctypes as C
from ctypes import wintypes as W
import json
import math
from pathlib import Path
import statistics

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QColor, QFont, QPainter
from PyQt6.QtWidgets import QApplication, QPushButton, QWidget

from .. import windows
from ..i18n import LANGUAGES, translate
from ..lyric_paint import load_bundled_font, lyric_font, lyric_layer
from ..lyrics import LyricLine, Lyrics, normalize
from ..playback import PlaybackSnapshot
from ..styles import APPEARANCE_MODES, DEFAULTS, LYRIC_SOURCES, lyric_offset_seconds, normalized


def self_test(app, control, report_path, preview_path):
    from dataclasses import replace
    from unittest.mock import Mock, patch
    from PyQt6.QtTest import QTest
    from PyQt6.QtGui import QFontDatabase, QFontInfo, QImage
    from PIL import Image, ImageChops, ImageGrab, ImageStat
    from ..windows_capture import client_origin

    class Calibration(QWidget):
        pattern = "checker"
        period = 4

        def paintEvent(self, event):
            p = QPainter(self)
            if self.pattern == "checker":
                for y in range(0, self.height(), 12):
                    for x in range(0, self.width(), 12):
                        p.fillRect(x, y, 12, 12, QColor("#297ebb" if (x // 12 + y // 12) % 2 else "#f2c070"))
            else:
                p.fillRect(self.rect(), QColor("#202020"))
                if self.pattern == "vertical":
                    for x in range(0, self.width(), self.period):
                        p.fillRect(x, 0, self.period // 2, self.height(), QColor("#e0e0e0"))
                else:
                    for y in range(0, self.height(), self.period):
                        p.fillRect(0, y, self.width(), self.period // 2, QColor("#e0e0e0"))
            p.end()

    def image():
        q = control.glass.view.grabFramebuffer().convertToFormat(QImage.Format.Format_RGBA8888)
        return Image.frombytes("RGBA", (q.width(), q.height()), q.bits().asstring(q.sizeInBytes())).convert("RGB")

    def sampled_frame(pad):
        deadline = windows.time.perf_counter() + 3
        while glass.capture.capture(int(glass.winId()), pad) is None:
            assert windows.time.perf_counter() < deadline, "Timed out waiting for a fresh background frame"
            QTest.qWait(10)

    def parameters(**values):
        for key, number in values.items():
            if key == "fps": control.fps.setCurrentIndex(control.fps.findData(number))
            elif key == "appearance_mode": control.appearance.setCurrentIndex(control.appearance.findData(number))
            else: control.sliders[key].setValue(number // (10 if key == "width" else 1))
        control.glass.refresh(); QTest.qWait(300)
        assert control.error is None, control.error

    result = {}
    calibration = Calibration()
    calibration.setWindowTitle("MoonLyrics render calibration")
    calibration.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    screen = QApplication.primaryScreen().availableGeometry()
    calibration.setGeometry(screen.left() + 100, screen.top() + 70, 1000, 440)
    calibration.show()
    glass = control.glass
    glass.move(calibration.x() + 110, calibration.y() + 150)
    glass.show(); QTest.qWait(700)
    try:
        font_id = load_bundled_font()
        assert font_id >= 0, "The packaged default font is missing or invalid"
        QFontDatabase.removeApplicationFont(font_id)
        default_font = QFontInfo(lyric_font(None))
        assert default_font.family() == "Noto Sans SC Black" and default_font.weight() == QFont.Weight.Black
        assert "SIL OPEN FONT LICENSE" in (Path(__file__).resolve().parents[2] / "assets" / "NotoSansSC-OFL.txt").read_text(encoding="utf-8")
        result["bundled_default_font"] = dict(family=default_font.family(), weight=default_font.weight(), license_included=True)
        assert [control.appearance.itemData(i) for i in range(control.appearance.count())] == list(APPEARANCE_MODES)
        assert set(control.sliders) == {"width", "height", "lyric_font_size"}
        migrated = normalized(dict(transparency_level=47, transparency_scale=100, width=640, lyric_font="Segoe UI"))
        assert migrated["appearance_mode"] == "system" and migrated["width"] == 640 and migrated["lyric_font"] == "Segoe UI"
        assert "transparency_level" not in migrated
        for mode in APPEARANCE_MODES:
            restored = normalized(dict(appearance_mode=mode))
            assert restored["appearance_mode"] == mode and normalized(json.loads(json.dumps(restored))) == restored
        assert normalized(dict(appearance_mode=[]))["appearance_mode"] == "system"
        assert "MIT License" in (Path(__file__).resolve().parents[2] / "assets" / "Glasswork-LICENSE.txt").read_text(encoding="utf-8")
        assert "MIT License" in (Path(__file__).resolve().parents[2] / "assets" / "Atrium-LICENSE.txt").read_text(encoding="utf-8")
        result["appearance_modes"] = dict(choices=list(APPEARANCE_MODES), default="system", legacy_settings_migrated=True,
                                          glasswork_license_included=True, atrium_license_included=True)
        assert glass.view.ready, "GPU renderer did not initialize"
        assert not control.error, control.error
        glass.view.show_text = False
        parameters(appearance_mode="day")
        glass.timer.stop(); glass.hide(); QTest.qWait(120)
        geometry = glass.view.frame_geometry
        sampled_frame(geometry[2])
        baseline = C.string_at(glass.capture.bits, math.prod(glass.capture.size) * 4)
        raw_image = Image.frombytes("RGB", glass.capture.size, baseline, "raw", "BGRX", 0,
                                    1 if glass.capture.top_down else -1)
        colors = sorted(raw_image.getcolors(raw_image.width * raw_image.height), reverse=True)
        result["calibration_dominant_colors"] = colors[:2]
        assert all(color in [(41, 126, 187), (242, 192, 112)] for _, color in colors[:2]), "Calibration window is obscured"
        glass.show(); QTest.qWait(200); glass.timer.stop()
        sampled_frame(geometry[2])
        after = C.string_at(glass.capture.bits, len(baseline))
        difference = sum(abs(a - b) for a, b in zip(baseline, after)) / len(baseline)
        assert difference < .05, f"Capture includes overlay or changing background: {difference}"
        result["capture_exclusion_mean_byte_difference"] = difference
        origin = W.POINT()
        assert client_origin(int(glass.winId()), C.byref(origin))
        fw, fh, pad = geometry
        visible = ImageGrab.grab(bbox=(origin.x, origin.y, origin.x + fw, origin.y + fh), all_screens=True)
        clean_background = raw_image.crop((pad, pad, pad + fw, pad + fh))
        visible_difference = sum(ImageStat.Stat(ImageChops.difference(visible.convert("RGB"), clean_background)).mean) / 3
        assert visible_difference > 5, "The lyric window is still excluded from ordinary screenshots"
        assert not windows.get_window_long(int(glass.winId()), -20) & 0x80, "The lyric window is a tool window"
        owner = windows.api(windows.user32, "GetWindow", W.HWND, W.HWND, W.UINT)(int(glass.winId()), 4)
        assert not owner, "The lyric window is owned by another window"
        result["capture_compatibility"] = dict(ordinary_screenshot_visible=True, private_sampling_excludes_overlay=True,
                                               normal_unowned_window=True, screenshot_mean_difference=visible_difference)
        frame_count = glass.view.frames

        with patch.object(glass.view, "take_frame", side_effect=C.WinError(5)):
            glass.refresh()
        assert glass.retry_delay == 1000 and glass.timer.isActive() and not glass.paused
        # Repaint the retained GPU texture while the background sampler cannot initialize.
        with patch("moonlyrics.windows_capture.mag_initialize", return_value=False):
            QTest.qWait(1200)
            assert glass.retry_delay == 2000 and glass.capture.size == (0, 0)
            image()
            assert glass.view.ready and control.error is None
        calibration.pattern = "vertical"; calibration.update()
        deadline = windows.time.perf_counter() + 3
        while glass.retry_delay and windows.time.perf_counter() < deadline:
            QTest.qWait(50)
        assert glass.retry_delay == 0 and glass.timer.isActive() and not glass.paused
        assert glass.view.frames > frame_count and glass.view.ready and control.error is None
        assert "已恢复" in control.status.text() and control.status.objectName() != "errorStatus"
        fresh = C.string_at(glass.capture.bits, len(baseline))
        assert sum(abs(a - b) for a, b in zip(baseline, fresh)) / len(baseline) > 5, "Recovered capture still contains the old background"
        affinity = W.DWORD()
        assert windows.get_affinity(int(glass.winId()), C.byref(affinity)) and affinity.value == 0
        result["capture_recovery"] = dict(access_denied=True, automatic_retry=True, native_resources_rebuilt=True,
                                            retained_texture=True, fresh_background=True, exclusion_preserved=True)
        glass.timer.stop()
        calibration.pattern = "checker"; calibration.update(); QTest.qWait(100)
        parameters(appearance_mode="day"); day = image()
        parameters(appearance_mode="night"); night = image()
        center = (round(day.width*.2), round(day.height*.35), round(day.width*.8), round(day.height*.65))
        difference = sum(ImageStat.Stat(ImageChops.difference(day, night).crop(center)).mean)/3
        assert difference > 15, difference
        assert glass.view.blur_key == 2*glass.view.devicePixelRatioF()
        assert glass.view.lens_fbo.isValid() and glass.view.lens_size == (glass.width(), glass.height())
        result["glasswork_material"] = dict(day_night_difference=difference, blur_css_px=2, cached_rim_lens=True)
        # Changing appearance must repaint retained pixels without resuming paused capture.
        control.toggle_pause(); assert glass.paused and not glass.timer.isActive()
        before = glass.view.frames
        control.appearance.setCurrentIndex(control.appearance.findData("day")); QTest.qWait(100)
        assert glass.view.dark_text and glass.view.frames > before and glass.paused and not glass.timer.isActive()
        with patch("moonlyrics.windows.system_is_dark", return_value=True):
            control.appearance.setCurrentIndex(control.appearance.findData("system")); control.sample()
            assert glass.view.night
            control.appearance.setCurrentIndex(control.appearance.findData("day")); control.sample()
            assert not glass.view.night
        with patch("moonlyrics.windows.system_is_dark", return_value=False):
            control.appearance.setCurrentIndex(control.appearance.findData("system")); control.sample()
            assert not glass.view.night
            control.appearance.setCurrentIndex(control.appearance.findData("night")); control.sample()
            assert glass.view.night
        result["appearance_modes"].update(paused_refresh_switch=True, system_theme_follow=True, explicit_override=True)
        control.toggle_pause(); assert not glass.paused
        parameters(appearance_mode="day")
        clear_frame = glass.view.grabFramebuffer()
        assert clear_frame.pixelColor(clear_frame.width()//2, clear_frame.height()//2).alpha() == 255
        result["background_alpha"] = 255
        glass.view.show_text = True
        result["profiles"] = {}
        for name, values in (("day_30fps", dict(appearance_mode="day", fps=30)),
                             ("night_30fps", dict(appearance_mode="night", fps=30))):
            parameters(**values); glass.timer.start(round(1000 / values["fps"]))
            QTest.qWait(1200); control.samples.clear()
            for _ in range(7): QTest.qWait(1000)
            samples = list(control.samples)
            result["profiles"][name] = {key: statistics.mean(s[key] for s in samples if s[key] is not None)
                                        for key in samples[0] if any(s[key] is not None for s in samples)}
        parameters(appearance_mode="day", width=580, height=80, fps=30)
        location = glass.pos()
        QTest.mousePress(glass, Qt.MouseButton.LeftButton, pos=QPoint(80, 40))
        glass.timer.stop(); QTest.qWait(80)
        origin_fn = windows.api(windows.user32, "ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))
        tracked, before_frames = 0, glass.view.frames
        held_dark_text = glass.view.dark_text
        with patch.object(glass.view.gl, "glTexSubImage2D", wraps=glass.view.gl.glTexSubImage2D) as upload, \
                patch.object(glass.view.gl, "glTexImage2D", wraps=glass.view.gl.glTexImage2D) as allocate, \
                patch.object(glass.view, "draw", wraps=glass.view.draw) as draw:
            for step in range(30):
                glass.move(location + QPoint(step*4, 0)); QTest.qWait(12)
                origin = W.POINT(); assert origin_fn(int(glass.winId()), C.byref(origin))
                pad = glass.view.frame_geometry[2]
                key = glass.capture.frame_key
                tracked += bool(key and key[1:3] == (origin.x-pad, origin.y-pad))
        gpu_uploads = upload.call_count+allocate.call_count
        blur_passes = sum(call.args[0] is glass.view.blur_program for call in draw.call_args_list)
        assert tracked >= 20 and glass.view.frames-before_frames >= 10, (tracked, glass.view.frames-before_frames)
        assert gpu_uploads <= 3 and blur_passes <= 6, (gpu_uploads, blur_passes)
        assert glass.view.dark_text == held_dark_text
        result["drag_background_tracking"] = dict(current_position_crops=tracked, steps=30,
                                                   rendered_frames=glass.view.frames-before_frames,
                                                   gpu_uploads=gpu_uploads, blur_passes=blur_passes, stable_appearance=True)
        QTest.mouseRelease(glass, Qt.MouseButton.LeftButton, pos=QPoint(80, 40))
        glass.move(location); QTest.qWait(80)
        control.set_playback(PlaybackSnapshot(title="月光轻轻落在窗台", artist="MoonLyrics",
                                             album="播放信息测试", status="paused", position=64., duration=270.))
        control.update_playback_display()  # Hidden settings refresh only when explicitly requested.
        assert control.media_time.text() == "1:04 / 4:30"
        assert control.media_status.text() == "已暂停"
        assert control.media_progress.value() == round(64 / 270 * 1000)
        assert "月光轻轻落在窗台" in glass.view.primary_text
        result["playback_display"] = True
        original_order = control.settings["lyric_source_order"]
        control.source_choices[0].setCurrentIndex(control.source_choices[0].findData("qq"))
        assert control.settings["lyric_source_order"][0] == "qq"
        assert len(set(choice.currentData() for choice in control.source_choices)) == 3
        assert all(choice.count() == len(LYRIC_SOURCES) for choice in control.source_choices)
        assert normalized(json.loads(json.dumps(control.settings)))["lyric_source_order"] == control.settings["lyric_source_order"]
        for choice, source in zip(control.source_choices, original_order):
            choice.setCurrentIndex(choice.findData(source))
        assert control.settings["lyric_source_order"] == original_order
        result["source_priority_controls"] = True
        assert normalize("遠走高飛") == normalize("远走高飞")
        control.media_timer.stop()
        control.lyric_debounce.stop()
        control.change_lyric_offset(DEFAULTS["lyric_offset_ms"] - control.settings["lyric_offset_ms"])
        assert control.lyric_timing.text() == "标准"
        document = Lyrics((LyricLine(60., "上面一行轻轻隐去"), LyricLine(64., "中间一行清晰显示"),
                           LyricLine(68., "下面一行渐渐出现"), LyricLine(72., "下一句等待时光")), "LRCLIB")
        control.lyric_request = 8
        control.accept_lyrics(7, document, "旧请求")
        assert glass.view.lyrics is None, "An old song replaced the current lyrics"
        control.accept_lyrics(8, document, "已匹配 · LRCLIB · 4 行")
        assert glass.view.lyric_index == 1
        glass.view.set_lyric_time(67.675)
        assert abs(glass.view.scroll_position - 1.5) < 1e-7, "Lyric movement did not ease in before the cue"
        glass.view.set_lyric_time(68.)
        assert glass.view.scroll_position == 2.
        base = windows.time.perf_counter()
        scroll_samples = []
        def playback_at(position, elapsed, status="playing"):
            with patch("time.perf_counter", return_value=base + elapsed):
                control.set_playback(PlaybackSnapshot(title="月光轻轻落在窗台", artist="MoonLyrics",
                                                     album="播放信息测试", status=status, position=position - 1,
                                                     duration=270., observed_at=base + elapsed))
                scroll_samples.append(glass.view.scroll_position)
        for elapsed, position in ((0., 67.85), (.2, 68.05), (.25, 67.96), (.3, 68.03), (.35, 67.98), (.5, 68.12)):
            playback_at(position, elapsed)
        assert all(b >= a for a, b in zip(scroll_samples, scroll_samples[1:])), scroll_samples
        playback_at(72.1, .6)
        assert glass.view.scroll_position == 3., "Forward seek did not reset the visible lyric"
        playback_at(60.1, .7)
        assert glass.view.scroll_position == 0., "Backward seek did not reset the visible lyric"
        playback_at(67.9, .8, "paused")
        assert glass.view.lyric_index == 1
        control.change_lyric_offset(100)
        assert glass.view.lyric_index == 2 and control.lyric_timing.text() == "提前 0.1 秒"
        control.change_lyric_offset(-100)
        assert glass.view.lyric_index == 1
        control.change_lyric_offset(-1000)
        assert control.lyric_timing.text() == "延后 1.0 秒"
        next(button for button in control.findChildren(QPushButton) if button.text() == "重置").click()
        assert control.settings["lyric_offset_ms"] == 1000 and control.lyric_timing.text() == "标准"
        result["calibration_base_advance_seconds"] = lyric_offset_seconds(control.settings)
        playback_at(64.1, .9, "paused")
        QTest.qWait(100)
        control.update_playback_display()
        assert glass.view.scroll_position == 1.
        layer = lyric_layer(document, 1., glass.width(), glass.height(), glass.devicePixelRatioF(), False)
        rgba = layer.convertToFormat(QImage.Format.Format_RGBA8888)
        alpha = Image.frombytes("RGBA", (rgba.width(), rgba.height()), rgba.bits().asstring(rgba.sizeInBytes())).getchannel("A")
        assert alpha.getextrema()[1] > 200
        assert max(alpha.crop((0, 0, alpha.width, 1)).getdata()) <= 4
        assert max(alpha.crop((0, alpha.height - 1, alpha.width, alpha.height)).getdata()) <= 4
        assert alpha.getpixel((0, 0)) == alpha.getpixel((alpha.width - 1, 0)) == 0
        areas = [ImageStat.Stat(alpha.crop((0, round(alpha.height * a), alpha.width, round(alpha.height * b)))).mean[0]
                 for a, b in ((0., .28), (.34, .66), (.72, 1.))]
        assert areas[1] > max(areas[0], areas[2]) * 1.5, areas
        result["lyrics_viewport"] = dict(clipped=True, edge_fade=True, center_emphasis=True,
                                         animated_scroll=True, seek_and_pause=True, stale_result_rejected=True,
                                         jitter_no_rewind=True, arrives_on_cue=True, timing_calibration=True)
        original_font = control.settings["lyric_font"]
        font_document = Lyrics((LyricLine(60., "Previous line"), LyricLine(64., "Moonlight · 月光"),
                                LyricLine(74., "Next line")))
        glass.view.set_lyrics(font_document, 64.1); QTest.qWait(50)
        before_font = image()
        font_index = control.font_choice.findText("Consolas")
        assert font_index >= 0, "System font selector did not load the installed fonts"
        control.font_choice.setCurrentIndex(font_index); QTest.qWait(50)
        assert control.settings["lyric_font"] == "Consolas"
        assert sum(ImageStat.Stat(ImageChops.difference(before_font, image())).mean) > .2
        assert normalized(json.loads(json.dumps(control.settings)))["lyric_font"] == "Consolas"
        long_document = Lyrics((LyricLine(64., "Moonlight through the window · 月光落在窗台 · " * 3),
                                LyricLine(74., "Next line")))
        glass.view.set_lyrics(long_document, 64.1); QTest.qWait(50)
        before_pan = image()
        glass.view.set_lyric_time(73.25); QTest.qWait(50)
        assert glass.view.pan_position == (0, 1.) and glass.view.scroll_position == 0., (glass.view.pan_position, glass.view.scroll_position)
        assert sum(ImageStat.Stat(ImageChops.difference(before_pan, image())).mean) > .2
        glass.view.set_lyric_time(64.); assert glass.view.pan_position == (0, 0.)
        control.font_choice.setCurrentFont(QFont(original_font))
        glass.view.set_lyrics(document, 64.1)
        result["lyric_typography"] = dict(live_font_switch=True, font_saved=True, fixed_font_size=True,
                                          long_line_pan=True, seek_resets_pan=True)
        # Desktop sampling was verified above; keep it out of settings animation timing checks.
        glass.timer.stop()
        assert not app.windowIcon().isNull() and not control.windowIcon().isNull()
        control.move(screen.right() - control.width() - 30, screen.top() + 30)
        control.show(); QTest.qWait(200)
        original_size = control.size()
        control.resize(control.minimumWidth(), control.minimumHeight()); QTest.qWait(100)
        assert control.scroll.widget().width() <= control.scroll.viewport().width(), "Settings fields are clipped at minimum width"
        control.resize(original_size)
        QTest.mouseDClick(control.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(250, 25))
        QTest.qWait(100); assert control.isMaximized()
        QTest.mouseDClick(control.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(250, 25))
        QTest.qWait(100); assert not control.isMaximized()
        settings_backdrop = control.settings_backdrop
        deadline = windows.time.perf_counter()+3
        while not control.backdrop_active and windows.time.perf_counter()<deadline:
            QTest.qWait(50)
        assert control.backdrop_active and settings_backdrop.view.ready, "Shared settings glass did not initialize"
        # Check the actual screen before any widget/FBO grab. GPU readback
        # alone can pass even when the native window omits the glass layer.
        calibration.hide()
        screen_backdrop=QWidget()
        screen_backdrop.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        screen_backdrop.setGeometry(control.geometry())
        screen_backdrop.setStyleSheet('background:#297ebb')
        screen_backdrop.show();control.raise_();control.activateWindow()
        try:
            for mode in ('day','night'):
                control.appearance_buttons[mode].click();QTest.qWait(150)
                origin=W.POINT();assert client_origin(int(control.winId()),C.byref(origin))
                scale=control.devicePixelRatioF();px=origin.x+round(12*scale);py=origin.y+round(200*scale)
                color=ImageGrab.grab(bbox=(px,py,px+1,py+1),all_screens=True).getpixel((0,0))[:3]
                assert sum(abs(a-b) for a,b in zip(color,(41,126,187)))>65, ('Settings screen backdrop missing',mode,color)
            control.hide();QTest.qWait(3250)
            assert settings_backdrop.released and settings_backdrop.view.texture_size==(0,0)
            control.restore_settings()
            deadline=windows.time.perf_counter()+3
            while not control.backdrop_active and windows.time.perf_counter()<deadline:QTest.qWait(50)
            QTest.qWait(100)
            assert control.backdrop_active and settings_backdrop.view.ready
            origin=W.POINT();assert client_origin(int(control.winId()),C.byref(origin))
            px=origin.x+round(12*scale);py=origin.y+round(200*scale)
            color=ImageGrab.grab(bbox=(px,py,px+1,py+1),all_screens=True).getpixel((0,0))[:3]
            assert sum(abs(a-b) for a,b in zip(color,(41,126,187)))>65, ('Released settings backdrop did not recover',color)
        finally:
            screen_backdrop.close();screen_backdrop.deleteLater();calibration.show()
        settings_frame = settings_backdrop.view.grabFramebuffer()
        assert settings_frame.pixelColor(settings_frame.width()//2, settings_frame.height()//2).alpha() == 255
        assert settings_frame.pixelColor(2, 2).alpha() == 0, "Settings corners expose a second background surface"
        for mode in APPEARANCE_MODES:
            control.appearance_buttons[mode].click(); QTest.qWait(100)
            assert control.settings["appearance_mode"] == mode and control.windowOpacity() == 1
            assert control.night == glass.view.night == settings_backdrop.view.night
            assert control.appearance_buttons[mode].isChecked()
            if preview_path:
                control.grab().save(str(preview_path.with_name(f"settings-window-{mode}.png")))
        control.appearance.setCurrentIndex(control.appearance.findData("day"))
        control.minimize_settings(); QTest.qWait(50)
        visible = windows.api(windows.user32, "IsWindowVisible", W.BOOL, W.HWND)
        assert not control.isVisible() and not visible(int(control.winId())) and glass.isVisible()
        assert not settings_backdrop.timer.isActive() and settings_backdrop.capture.size == (0, 0)
        assert not hasattr(control, "tray") and not hasattr(control, "lock")
        style = windows.get_window_long(int(glass.winId()), -20)
        assert style & 0x08000000 and not style & 0x00040000, "Lyric bar creates a taskbar entry"
        QTest.mouseClick(glass, Qt.MouseButton.RightButton, pos=QPoint(80, 40)); QTest.qWait(50)
        assert control.isVisible() and not control.isMinimized()
        control.showMinimized(); QTest.qWait(50)
        assert not control.isVisible() and glass.isVisible()
        QTest.mouseClick(glass, Qt.MouseButton.RightButton, pos=QPoint(80, 40)); QTest.qWait(50)
        assert control.isVisible() and not control.isMinimized()
        control.showMinimized(); control.restore_settings(); QTest.qWait(50)
        assert control.isVisible(), "A stale minimize hid restored Settings"
        control.restore_settings(); QTest.qWait(100)
        settings_backdrop.stop(); settings_backdrop.view.hide()
        control.backdrop_active = False; control.update(); QTest.qWait(50)
        fallback = control.grab().toImage(); ratio = fallback.devicePixelRatio()
        pixel = fallback.pixelColor(round(15*ratio), round(200*ratio))
        assert pixel.alpha() == 255 and pixel.getRgb()[:3] == control.material[:3], pixel.getRgb()
        settings_backdrop.view.show(); settings_backdrop.start(); QTest.qWait(150)
        scroll = control.scroll.verticalScrollBar()
        scroll.setValue(scroll.maximum()); QTest.qWait(100)
        assert scroll.value() == scroll.maximum()
        assert control.runtime_button.isVisibleTo(control.scroll)
        control.runtime_button.click(); QTest.qWait(50)
        assert control.runtime_menu.isVisible() and control.status.isVisibleTo(control.runtime_menu)
        assert control.language.isVisibleTo(control.runtime_menu) and control.clear_lyrics_cache.isVisibleTo(control.runtime_menu)
        control.runtime_menu.hide()
        scroll.setValue(0)
        result["settings_ui"] = dict(appearance_modes=list(APPEARANCE_MODES), icon=True, scroll=True, minimum_size=True, title_bar=True, opaque_fallback=True,
                                      shared_glass=control.backdrop_active, shared_day_night=True,
                                      hidden_sampling_stops=True, hidden_minimize=True,
                                      approved_mockup_layout=True, advanced_controls_in_status=True,
                                      real_screen_background=True,released_background_recovers=True)
        control.hide()
        QTest.mouseClick(glass, Qt.MouseButton.RightButton, pos=QPoint(80, 40)); QTest.qWait(50)
        assert control.isVisible() and not control.isMinimized() and glass.drag_anchor is None
        assert not glass.windowFlags() & Qt.WindowType.WindowTransparentForInput
        result["settings_recovery"] = dict(hidden_minimize=True, lyric_right_click=True,
            no_tray=True, no_hotkey=True, no_lock=True, stale_minimize_guard=True)
        for language in LANGUAGES:
            control.language.setCurrentIndex(control.language.findData(language)); QTest.qWait(100)
            assert control.scroll.widget().width() <= control.scroll.viewport().width(), f"Settings overflow in {language}"
            assert control.retry_lyrics.text() == translate(language, "重新匹配")
            assert all(control.appearance.itemText(i) == translate(language, label)
                       for i, label in enumerate(APPEARANCE_MODES.values()))
            assert control.lyric_timing.text() == translate(language, "标准")
            assert windows.__version__ in control.version_label.text()
            if preview_path:
                control.scroll.widget().grab().save(str(preview_path.with_name(f"settings-{language}.png")))
        control.language.setCurrentIndex(control.language.findData("zh_CN"))
        control.fps.setCurrentIndex(control.fps.findData(120))
        assert control.settings["fps"] == 120 and glass.timer.interval() == round(1000 / 120)
        QTest.qWait(200)
        control.fps.setCurrentIndex(control.fps.findData(30)); glass.timer.stop()
        assert control.version_label.isVisibleTo(control.scroll)
        location = glass.pos()
        bounds = glass.screen().availableGeometry()
        for button in control.position_buttons:
            button.click()
            assert bounds.contains(glass.geometry()), "A quick position put the lyric bar outside the work area"
        glass.move(location)
        result["settings_controls"] = dict(languages=list(LANGUAGES), width_step_px=10, max_fps=120,
                                           calibration_standard=True, quick_positions=6, version=windows.__version__)
        original_reader, original_playback = control.media_reader, control.playback
        fake_reader = Mock(request_command=Mock(return_value=True))
        try:
            control.media_reader = fake_reader
            control.set_playback(replace(original_playback, controls=("previous", "toggle", "next")))
            sampled_frame(glass.view.frame_geometry[2])
            background = C.string_at(glass.capture.bits, math.prod(glass.capture.size) * 4)
            glass.reveal_transport(True); QTest.qWait(230)
            assert glass.transport.isVisible() and glass.view.control_space == glass.transport.width()
            assert glass.view.lyric_width() == glass.transport.x()
            assert glass.transport.geometry().right() == glass.rect().right()
            assert glass.transport.y() == 0 and glass.transport.height() == glass.height()
            sampled_frame(glass.view.frame_geometry[2])
            after_controls = C.string_at(glass.capture.bits, len(background))
            assert sum(abs(a - b) for a, b in zip(background, after_controls)) / len(background) < .05
            location = glass.pos()
            for action, button in glass.media_buttons.items():
                assert button.isEnabled() and not button.icon().isNull()
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                fake_reader.request_command.assert_called_with(action)
                assert control.media_command_busy and not button.isEnabled()
                assert glass.pos() == location and glass.drag_anchor is None
                control.media_command_finished(action, "")
            assert fake_reader.request_command.call_count == 3
            if preview_path:
                origin = W.POINT(); assert client_origin(int(glass.winId()), C.byref(origin))
                rect = W.RECT(); assert windows.api(windows.user32, "GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))(int(glass.winId()), C.byref(rect))
                ImageGrab.grab(bbox=(origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom), all_screens=True).save(str(preview_path.with_name("hover-controls.png")))
            glass.reveal_transport(False); QTest.qWait(210)
            assert not glass.transport.isVisible() and glass.view.control_space == 0
        finally:
            control.media_reader = original_reader
            control.set_playback(original_playback)
        result["media_controls"] = dict(hover_fade=True, command_routing=True,
                                        no_drag=True, private_capture_exclusion=True, shared_glass=True, aligned_outer_corners=True)
        glass.view.update(); QTest.qWait(100)
        result["renderer"] = glass.view.renderer
        result["device_pixel_ratio"] = glass.devicePixelRatioF()
        result["ok"] = True
        if preview_path:
            glass.view.grabFramebuffer().save(str(preview_path))
            control.grab().save(str(preview_path.with_name("glass-controls.png")))
            for mode in APPEARANCE_MODES:
                parameters(appearance_mode=mode)
                glass.view.grabFramebuffer().save(str(preview_path.with_name(f"material-{mode}.png")))
        control.minimize_settings()  # Exercise shutdown while settings are hidden.
    except Exception as exc:
        windows.LOG.exception("Self-test failed")
        result.update(ok=False, error=str(exc))
    finally:
        calibration.close(); control.close()
    if result.get("ok"):
        assert not glass.isVisible()
        result["settings_ui"]["hidden_settings_exit"] = True
    if report_path:
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0 if result.get("ok") else 1
