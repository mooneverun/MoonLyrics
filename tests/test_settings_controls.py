"""Verify live language changes and the settings controls without accessing playback services."""
import json
from pathlib import Path
from string import Formatter
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from moonlyrics import __version__
from moonlyrics.i18n import LANGUAGES, TEXTS, TRADITIONAL_TEXTS, translate, translate_message
from moonlyrics.styles import DEFAULTS, STOREFRONTS, normalized

if sys.platform == "win32":
    from PyQt6.QtCore import QEvent, QPointF, QRect, Qt, QTimer
    from PyQt6.QtGui import QFont, QFontDatabase, QMouseEvent
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QStyle, QStyleOptionComboBox
    from moonlyrics import windows as native
    from moonlyrics.lyrics import CandidateChoice, Lyrics, LyricLine
    from moonlyrics.playback import PlaybackSnapshot


class SettingsTextTests(unittest.TestCase):
    def test_every_translation_preserves_format_fields(self):
        def fields(text):
            return {(name, spec, conversion) for _, name, spec, conversion in Formatter().parse(text)
                    if name is not None}

        locales = ("zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR")
        for source, translations in TEXTS.items():
            self.assertEqual(len(translations), 3, source)
            for locale in locales:
                with self.subTest(locale=locale, source=source):
                    text = translate(locale, source)
                    self.assertTrue(text.strip())
                    self.assertEqual(fields(source), fields(text))
            for locale, expected in zip(locales[2:], translations):
                self.assertEqual(translate(locale, source), expected, source)

    def test_release_ui_keys_are_registered(self):
        keys = {
            *STOREFRONTS.values(), "歌词字号", "自定义位置", "选择歌词",
            "输入歌曲名或歌手", "搜索", "导入本地歌词", "同步歌词文件 (*.lrc *.yrc *.krc)",
            "应用所选歌词", "候选歌词", "当前已选", "待人工确认", "搜索结果",
            "搜索候选歌词或导入文件", "未找到候选歌词", "正在搜索候选歌词…",
            "正在获取所选歌词…", "正在导入歌词…", "无法取得所选候选的同步歌词",
            "已应用所选歌词", "请选择 LRC、YRC 或 KRC 文件", "歌词文件超过 1 MB",
            "无法读取歌词文件", "文件中没有可用的同步歌词", "本地歌词",
            "已导入本地歌词", "歌词操作失败，请重试", "取样后端：{backend}",
            "Windows 放大镜", "Windows 图形捕获（WGC）", "MoonLyrics 无法启动",
            "无法与 MoonLyrics 建立本地通信，请重试。",
        }
        self.assertFalse(keys - TEXTS.keys())
        self.assertFalse(TRADITIONAL_TEXTS.keys() - TEXTS.keys())
        self.assertEqual(translate("zh_TW", "导入本地歌词"), "匯入本機歌詞")

    def test_language_width_and_fps_preferences_round_trip_and_migrate(self):
        for language in LANGUAGES:
            settings = normalized(dict(language=language, width=583, fps=120))
            self.assertEqual((settings["language"], settings["width"], settings["fps"]), (language, 580, 120))
            self.assertEqual(normalized(json.loads(json.dumps(settings))), settings)
        for invalid in (None, [], "unknown"):
            self.assertEqual(normalized(dict(language=invalid))["language"], "zh_CN")
        for width, expected in ((320, 320), (325, 330), (959, 960), (10000, 960), (-10, 320)):
            self.assertEqual(normalized(dict(width=width))["width"], expected)

    def test_worker_retry_cache_and_source_messages_are_translated(self):
        message = "未找到可靠的同步歌词；6 秒后自动重试（2/2）"
        self.assertEqual(translate_message("en", message), "No reliable timed lyrics found; retrying in 6s (2/2)")
        self.assertEqual(translate_message("en", "已匹配 · 网易云音乐 · 71 行（缓存）"),
                         "Matched · NetEase Music · 71 lines (cached)")
        self.assertIn("2회", translate_message("ko", "未找到可靠的同步歌词（已重试 2 次）"))
        self.assertIn("歌詞", translate_message("zh_TW", "未找到可靠的同步歌词"))

    def test_version_uses_the_repository_version_file(self):
        self.assertEqual(__version__, (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip())


@unittest.skipUnless(sys.platform == "win32", "Windows settings integration")
class SettingsControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.control = native.Controls(dict(DEFAULTS), save=False, media=False)
        for timer in self.control.findChildren(QTimer):
            timer.stop()
        self.control.glass.paused = True

    def tearDown(self):
        for timer in self.control.findChildren(QTimer):
            timer.stop()
        self.control.glass.close()
        self.control.glass.deleteLater()
        self.control.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def language(self, code):
        self.control.language.setCurrentIndex(self.control.language.findData(code))

    def test_appearance_modes_preserve_playback_and_language_while_refresh_is_paused(self):
        document = Lyrics((LyricLine(1, "Moonlight 月光"), LyricLine(8, "Next")))
        self.control.set_playback(PlaybackSnapshot(status="paused", position=1, duration=20))
        self.control.glass.view.set_lyrics(document, 2.)
        self.assertNotIn("transparency_level", self.control.sliders)
        self.assertEqual([self.control.appearance.itemData(i) for i in range(3)], ["day", "night", "system"])
        with patch.object(self.control, "request_lyrics") as search:
            for mode in ("day", "night", "system"):
                self.control.appearance.setCurrentIndex(self.control.appearance.findData(mode))
                self.assertEqual(self.control.settings["appearance_mode"], mode)
                original = dict(self.control.settings)
                for language in LANGUAGES:
                    self.language(language)
                    self.assertEqual(self.control.appearance.currentText(),
                                     translate(language, native.APPEARANCE_MODES[mode]))
                    self.assertEqual(self.control.settings, original | {"language": language})
                    self.assertIs(self.control.glass.view.lyrics, document)
                    self.assertEqual(self.control.glass.view.lyric_time, 2.)
                    self.assertTrue(self.control.glass.paused)
                    self.assertEqual(normalized(json.loads(json.dumps(self.control.settings))), self.control.settings)
            search.assert_not_called()

    def test_system_mode_follows_theme_changes_and_explicit_modes_override_them(self):
        view = self.control.glass.view
        with patch.object(native, "system_is_dark", return_value=False):
            view.update_appearance()
            self.assertTrue(view.dark_text)
        with patch.object(native, "system_is_dark", return_value=True):
            self.app.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Dark)
            self.assertFalse(view.dark_text)
            self.control.appearance.setCurrentIndex(self.control.appearance.findData("day"))
            self.assertTrue(view.dark_text)
            self.app.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Dark)
            self.assertTrue(view.dark_text)
        self.control.appearance.setCurrentIndex(self.control.appearance.findData("night"))
        with patch.object(native, "system_is_dark", return_value=False):
            self.app.styleHints().colorSchemeChanged.emit(Qt.ColorScheme.Light)
            self.assertFalse(view.dark_text)
            self.control.appearance.setCurrentIndex(self.control.appearance.findData("system"))
            self.assertTrue(view.dark_text)

    def test_settings_share_the_lyric_theme_and_have_a_readable_native_fallback(self):
        colors = []
        for mode in ("day", "night"):
            self.control.appearance_buttons[mode].click()
            self.assertEqual(self.control.night, mode == 'night')
            self.assertEqual(self.control.glass.view.night, self.control.night)
            self.assertEqual(self.control.settings_backdrop.view.night, self.control.night)
            colors.append(self.control.material)
            self.assertEqual(self.control.material[3], 255)
            self.assertTrue(self.control.appearance_buttons[mode].isChecked())
            self.control.appearance_buttons[mode].click()
            self.assertTrue(self.control.appearance_buttons[mode].isChecked())
        self.assertNotEqual(colors[0], colors[1])

    def test_font_switch_updates_lyrics_without_searching_or_changing_ui_font(self):
        document = Lyrics((LyricLine(1, "Moonlight 月光 달빛"), LyricLine(8, "下一句")))
        self.control.set_playback(PlaybackSnapshot(status="paused", position=1, duration=20))
        self.control.glass.view.set_lyrics(document, 2.)
        self.control.glass.view.lyric_image_key = object()
        ui_font = self.control.font().family()
        family = next(f for f in QFontDatabase.families() if f != DEFAULTS["lyric_font"])
        with patch.object(self.control, "request_lyrics") as search, \
                patch.object(self.control.glass.view, "update") as repaint:
            self.control.font_choice.setCurrentFont(QFont(family))
            self.assertEqual(self.control.settings["lyric_font"], family)
            self.assertIsNone(self.control.glass.view.lyric_image_key)
            repaint.assert_called()
            for language in LANGUAGES:
                self.language(language)
                self.assertEqual(self.control.font_choice.accessibleName(), translate(language, "歌词字体"))
                self.assertEqual(self.control.font_choice.currentFont().family(), family)
            search.assert_not_called()
        self.assertIs(self.control.glass.view.lyrics, document)
        self.assertEqual(self.control.glass.view.lyric_time, 2.)
        self.assertEqual(self.control.font().family(), ui_font)
        restored = normalized(json.loads(json.dumps(self.control.settings)))
        self.assertEqual(restored["lyric_font"], family)
        self.assertTrue(self.control.glass.paused)

    def test_short_lines_reuse_the_image_and_long_lines_follow_the_playback_time(self):
        view = self.control.glass.view
        view.set_lyrics(Lyrics((LyricLine(1, "月光"), LyricLine(12, "下一句"))), 2.)
        with patch.object(view, "update") as repaint:
            for position in (2.1, 2.2, 3.):
                view.set_lyric_time(position)
            repaint.assert_not_called()
        view.set_lyrics(Lyrics((LyricLine(1, "月光" * 60), LyricLine(12, "下一句"))), 2.)
        with patch.object(view, "update") as repaint:
            view.set_lyric_time(5.)
            repaint.assert_called_once()
            pan = view.pan_position
            view.set_lyric_time(5.)
            self.assertEqual(view.pan_position, pan)
            self.assertEqual(repaint.call_count, 1)
            view.set_lyric_time(1.)
            self.assertEqual(view.pan_position, (0, 0.))
        self.control.set_playback(PlaybackSnapshot(status="paused", position=9.5, duration=10))
        self.control.glass.view.set_lyrics(Lyrics((LyricLine(1, "月光" * 80),)), 10.)
        self.control.update_playback_display()
        self.assertEqual(view.lyric_end_time, 11.)
        self.assertEqual(view.pan_position, (0, 1.))

    def test_live_switch_covers_static_dynamic_and_interaction_text_without_searching_again(self):
        self.control.set_playback(PlaybackSnapshot(title="等待 Apple Music", artist="歌手 Artist 가수", album="繁體專輯",
                                                  status="paused", position=30, duration=180))
        document = Lyrics((LyricLine(1, "歌詞 그대로"),), "网易云音乐", "等待 Apple Music", "歌手 Artist 가수")
        self.control.accept_lyrics(self.control.lyric_request, document, "已匹配 · 网易云音乐 · 1 行（缓存）")
        self.control.sample()
        order = self.control.settings["lyric_source_order"]
        with patch.object(self.control, "request_lyrics") as search:
            for language in ("en", "ja", "ko", "zh_TW", "zh_CN"):
                self.language(language)
                self.assertEqual(self.control.retry_lyrics.text(), translate(language, "重新匹配"))
                self.assertEqual(self.control.clear_lyrics_cache.text(), translate(language, "清空歌词缓存"))
                self.assertEqual(self.control.position_buttons[1].text(), translate(language, "上方"))
                self.assertEqual(self.control.interaction_hint.text(), translate(language,
                    "按住歌词条可拖动；右键歌词条打开设置。最小化后设置窗口隐藏。"))
                self.assertEqual(self.control.storefront.currentText(), translate(language, "中国大陆"))
                self.assertEqual(self.control.media_status.text(), translate(language, "已暂停"))
                self.assertEqual(self.control.lyric_timing.text(), translate(language, "标准"))
                self.assertEqual(self.control.capture_backend.text(), translate(language, "取样后端：{backend}",
                    backend=translate(language, "Windows 放大镜")))
                self.assertEqual(self.control.track_title.text(), "等待 Apple Music", "A song title was translated as UI text")
                self.assertEqual(self.control.track_details.text(), "歌手 Artist 가수 · 繁體專輯")
                self.assertIs(self.control.glass.view.lyrics, document)
                self.assertEqual(self.control.settings["lyric_source_order"], order)
                self.assertEqual(self.control.source_choices[0].accessibleName(),
                                 translate(language, "第 {position} 优先歌词源", position=1))
                self.assertIn(__version__, self.control.version_label.text())
                self.assertEqual(self.control.lyrics_status.text(), translate_message(language, self.control.lyrics_message))
            search.assert_not_called()
        self.language("en")
        self.assertIn("Memory", self.control.stats.text())
        self.assertIn("Desktop capture", self.control.timing.text())
        with patch.object(self.control.glass.capture, "_backend_name", "wgc"):
            self.control.render_stats()
            self.assertEqual(self.control.capture_backend.text(), "Capture backend: Windows Graphics Capture (WGC)")

    def test_status_error_and_pause_states_survive_language_switch(self):
        self.control.failed("无效的桌面取样尺寸")
        self.language("en")
        self.assertEqual(self.control.status.text(), "Refresh stopped: Invalid desktop capture size")
        self.assertEqual(self.control.pause.text(), "Retry refresh")
        self.assertEqual(self.control.status.objectName(), "errorStatus")
        self.control.capture_status_changed(True)
        self.language("ko")
        self.assertEqual(self.control.status.text(), translate("ko", "桌面取样暂时不可用，正在自动恢复…"))
        self.assertEqual(self.control.pause.text(), translate("ko", "继续刷新"))

    def test_source_names_fit_after_switching_languages_at_minimum_window_width(self):
        self.control.move(-30000, -30000)
        self.control.resize(self.control.minimumWidth(), self.control.minimumHeight())
        self.control.show()
        for language in LANGUAGES:
            self.language(language)
            self.app.processEvents()
            self.assertLessEqual(self.control.scroll.widget().width(), self.control.scroll.viewport().width())
            self.assertEqual(self.control.pick_lyrics.text(), translate(language, "选择歌词"))
            self.assertEqual(self.control.sliders["lyric_font_size"].accessibleName(), translate(language, "歌词字号"))
            for choice in self.control.source_choices:
                option = QStyleOptionComboBox(); choice.initStyleOption(option)
                rect = choice.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                                     QStyle.SubControl.SC_ComboBoxEditField, choice)
                self.assertGreaterEqual(rect.width(), choice.fontMetrics().horizontalAdvance(choice.currentText()),
                                        f"{language}: {choice.currentText()} is clipped")

    def test_size_slider_updates_repaints_saves_and_keeps_window_dimensions(self):
        c = self.control
        slider = c.sliders["lyric_font_size"]
        self.assertEqual((slider.minimum(), slider.value(), slider.maximum()), (16, 26, 48))
        c.glass.view.lyric_image_key = object()
        dimensions = c.glass.size()
        with patch.object(c, "schedule_save") as save, patch.object(c.glass.view, "update") as repaint:
            slider.setValue(42)
        self.assertEqual(c.settings["lyric_font_size"], 42)
        self.assertEqual(c.glass.size(), dimensions)
        self.assertIsNone(c.glass.view.lyric_image_key)
        save.assert_called_once()
        repaint.assert_called()

    def test_picker_search_apply_and_live_retranslation(self):
        c = self.control
        worker = c.lyrics_worker = Mock()
        self.assertFalse(c.pick_lyrics.isEnabled())
        c.set_playback(PlaybackSnapshot(status="paused", title="Moon", artist="Luna", duration=120))
        self.assertTrue(c.pick_lyrics.isEnabled())
        choice = CandidateChoice("qq", "QQ音乐", "qq01", "Moon", "Luna", "Album", 120., "selected")
        c.accept_candidates(c.lyric_request, [choice])
        c.pick_lyrics.click()
        dialog = c.lyric_dialog
        self.assertEqual(dialog.keyword.text(), "Luna Moon")
        self.assertIn("Album · 2:00", dialog.candidates.item(0).text())
        for language in LANGUAGES:
            self.language(language)
            self.assertEqual(dialog.windowTitle(), translate(language, "选择歌词"))
            self.assertIn(translate(language, "当前已选"), dialog.candidates.item(0).text())
        c.appearance_buttons["day"].click()
        day = dialog.styleSheet()
        c.appearance_buttons["night"].click()
        self.assertNotEqual(dialog.styleSheet(), day)
        dialog.keyword.setText("alternate keyword")
        dialog.search_button.click()
        worker.search_manual.assert_called_once_with(c.lyric_request, "alternate keyword", c.settings["lyric_source_order"])
        self.assertFalse(dialog.apply_button.isEnabled())
        c.accept_candidates(c.lyric_request - 1, [])
        self.assertTrue(dialog.busy)
        c.accept_candidates(c.lyric_request, [choice])
        dialog.candidates.itemDoubleClicked.emit(dialog.candidates.item(0))
        worker.select_candidate.assert_called_once()
        self.assertEqual(worker.select_candidate.call_args.args[-1], choice)
        document = Lyrics((LyricLine(1, "Moon"), LyricLine(2, "Light")), "QQ音乐", "Moon", "Luna")
        c.accept_lyrics(c.lyric_request, document, "已应用所选歌词")
        self.assertIs(c.glass.view.lyrics, document)
        self.assertIsNone(c.lyric_dialog)

    def test_picker_import_failure_preserves_playing_lyrics_and_stale_results_are_ignored(self):
        c = self.control
        worker = c.lyrics_worker = Mock()
        c.set_playback(PlaybackSnapshot(status="paused", title="Moon", artist="Luna", duration=120))
        original = Lyrics((LyricLine(1, "Original"), LyricLine(2, "Lyrics")), "LRCLIB")
        c.accept_lyrics(c.lyric_request, original, "已匹配")
        c.open_lyric_picker()
        dialog = c.lyric_dialog
        with patch("moonlyrics.lyric_picker.QFileDialog.getOpenFileName", return_value=("moon.krc", "")) as file_dialog:
            dialog.import_button.click()
        self.assertIn("*.lrc *.yrc *.krc", file_dialog.call_args.args[-1])
        self.assertEqual(worker.import_local.call_args.args[-1], "moon.krc")
        c.accept_lyrics(c.lyric_request, None, "文件中没有可用的同步歌词")
        self.assertIs(c.glass.view.lyrics, original)
        self.assertFalse(dialog.busy)
        dialog.file_selected.emit("other.lrc")
        old = c.lyric_request
        c.set_playback(PlaybackSnapshot(status="paused", title="Other", artist="Luna", duration=120))
        self.assertIsNone(c.lyric_dialog)
        c.accept_lyrics(old, original, "已导入本地歌词")
        self.assertIsNone(c.glass.view.lyrics)

    def test_width_keyboard_drag_units_and_boundaries_are_ten_pixels(self):
        slider = self.control.sliders["width"]
        self.assertEqual(self.control.settings["width"], 580)
        QTest.keyClick(slider, Qt.Key.Key_Right)
        self.assertEqual(self.control.settings["width"], 590)
        QTest.keyClick(slider, Qt.Key.Key_Left)
        self.assertEqual(self.control.settings["width"], 580)
        for value in range(slider.minimum(), slider.maximum() + 1):
            slider.setValue(value)
            self.assertEqual(self.control.settings["width"], value * 10)
            self.assertEqual(self.control.glass.width(), value * 10)
        self.assertEqual(self.control.settings["width"], 960)

    def test_120_fps_is_selectable_and_preserves_capture_recovery_rate(self):
        self.control.glass.move(-30000, -30000)
        self.control.glass.show()
        self.control.glass.paused = False
        self.control.fps.setCurrentIndex(self.control.fps.findData(120))
        self.assertEqual(self.control.settings["fps"], 120)
        self.assertTrue(self.control.glass.timer.isActive())
        self.assertEqual(self.control.glass.timer.interval(), round(1000 / 120))
        self.control.glass.retry_delay = 5000
        self.control.glass.timer.start(5000)
        self.control.fps.setCurrentIndex(self.control.fps.findData(60))
        self.assertEqual(self.control.glass.timer.interval(), 5000)

    def test_calibration_labels_use_the_existing_baseline_as_standard(self):
        self.assertEqual(self.control.lyric_timing.text(), "标准")
        self.assertEqual(self.control.settings["lyric_offset_ms"], 1000)
        self.control.change_lyric_offset(100)
        self.assertEqual(self.control.lyric_timing.text(), "提前 0.1 秒")
        self.control.change_lyric_offset(-200)
        self.assertEqual(self.control.lyric_timing.text(), "延后 0.1 秒")
        self.assertNotIn("1 秒", self.control.lyric_timing.toolTip())
        self.control.change_lyric_offset(100)
        self.language("en")
        self.assertEqual(self.control.lyric_timing.text(), "Standard")

    def test_all_six_positions_use_the_current_monitor_available_area(self):
        bounds = QRect(-1920, -180, 1920, 1040)
        screen = SimpleNamespace(availableGeometry=lambda: bounds)
        self.control.glass.resize(580, 80)
        expected = [(-1896, -156), (-1250, -156), (-604, -156),
                    (-1896, 756), (-1250, 756), (-604, 756)]
        with patch.object(native.QApplication, "screenAt", return_value=screen):
            for slot, (button, point) in enumerate(zip(self.control.position_buttons, expected)):
                button.click()
                self.assertEqual((self.control.glass.x(), self.control.glass.y()), point)
                self.assertEqual(self.control.settings["lyric_position"], slot)
                self.assertEqual((self.control.settings["lyric_x"], self.control.settings["lyric_y"]), point)
                self.assertEqual([item.isChecked() for item in self.control.position_buttons],
                                 [index == slot for index in range(6)])
        self.assertTrue(self.control.glass.paused, "Quick positioning resumed a paused capture")

    def test_first_launch_places_bar_at_the_checked_bottom_center_preset(self):
        c = self.control
        bounds = self.app.primaryScreen().availableGeometry()
        self.assertEqual(c.glass.x(), bounds.left() + (bounds.width() - c.glass.width()) // 2)
        self.assertTrue(c.position_buttons[4].isChecked())
        self.assertEqual(c.position_label.text(), "屏幕下方")
        self.assertEqual(c.settings["lyric_y"], c.glass.y())
        self.assertGreater(c.glass.geometry().center().y(), bounds.center().y())

    def test_startup_restores_coordinates_and_clamps_disconnected_monitor_positions(self):
        areas = (QRect(0, 40, 1600, 860), QRect(-1200, -200, 1200, 800))
        monitors = [SimpleNamespace(availableGeometry=lambda rect=rect: rect) for rect in areas]
        cases = ((-1150, -175, 0, -1150, -175, 1),
                 (-1600, -300, None, -1200, -200, 1),
                 (10 ** 30, 70, 5, 1020, 70, 0),
                 (1900, 910, None, 1020, 820, 0))
        for x, y, slot, expected_x, expected_y, monitor in cases:
            with self.subTest(x=x, y=y), patch.object(native.QApplication, "screens", return_value=monitors):
                settings = normalized(dict(lyric_x=x, lyric_y=y, lyric_position=slot))
                control = native.Controls(settings, save=False, media=False)
                try:
                    self.assertEqual((control.glass.x(), control.glass.y()), (expected_x, expected_y))
                    self.assertTrue(areas[monitor].contains(control.glass.geometry()))
                    self.assertEqual([i for i, b in enumerate(control.position_buttons) if b.isChecked()],
                                     [] if slot is None else [slot])
                    label = "自定义位置" if slot is None else "屏幕" + control.position_buttons[slot].text()
                    self.assertEqual(control.position_label.text(), label)
                finally:
                    control.glass.deleteLater()
                    control.deleteLater()
                    self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_drag_release_saves_custom_position_and_preset_exclusivity_recovers(self):
        c, glass = self.control, self.control.glass
        # A visible window is unnecessary for sending press/move/release events.
        button = Qt.MouseButton.LeftButton
        local = QPointF(40, 20)
        origin = QPointF(glass.mapToGlobal(local.toPoint()))
        def mouse(kind, global_position, pressed, buttons):
            return QMouseEvent(kind, local, global_position, pressed, buttons, Qt.KeyboardModifier.NoModifier)

        press = mouse(QEvent.Type.MouseButtonPress, origin, button, button)
        release = mouse(QEvent.Type.MouseButtonRelease, origin, button, Qt.MouseButton.NoButton)
        glass.mousePressEvent(press)
        glass.mouseReleaseEvent(release)
        self.assertEqual(c.settings["lyric_position"], 4)
        glass.mousePressEvent(press)
        destination = origin + QPointF(10, -32)
        glass.mouseMoveEvent(mouse(QEvent.Type.MouseMove, destination, Qt.MouseButton.NoButton, button))
        glass.mouseReleaseEvent(mouse(QEvent.Type.MouseButtonRelease, destination, button, Qt.MouseButton.NoButton))
        self.assertIsNone(c.settings["lyric_position"])
        self.assertEqual((c.settings["lyric_x"], c.settings["lyric_y"]), (glass.x(), glass.y()))
        self.assertFalse(any(item.isChecked() for item in c.position_buttons))
        for language in LANGUAGES:
            self.language(language)
            self.assertEqual(c.position_label.text(), translate(language, "自定义位置"))
        c.position_buttons[1].click()
        c.position_buttons[5].click()
        self.assertEqual([i for i, b in enumerate(c.position_buttons) if b.isChecked()], [5])
        self.assertEqual(c.settings["lyric_position"], 5)

    def test_storefronts_are_localized_and_selection_rematches(self):
        c = self.control
        self.assertEqual(c.storefront.currentData(), "cn")
        with patch.object(c, "request_lyrics") as search:
            for language in LANGUAGES:
                self.language(language)
                self.assertEqual(
                    {c.storefront.itemData(index): c.storefront.itemText(index) for index in range(c.storefront.count())},
                    {store: translate(language, label) for store, label in STOREFRONTS.items()})
            for storefront in ("jp", "kr", "gb", "sg", "tr"):
                c.storefront.setCurrentIndex(c.storefront.findData(storefront))
                self.assertEqual(c.settings["storefront"], storefront)
            self.assertEqual(search.call_count, 5)
            search.assert_called_with(force=True)

    def test_changes_restart_single_shot_save_and_write_latest_values(self):
        c = self.control
        c.save_enabled = True
        with TemporaryDirectory() as folder, patch.object(native, "APP_DIR", Path(folder)):
            path = Path(folder) / "settings.json"
            self.assertTrue(c.save_timer.isSingleShot())
            self.assertEqual(c.save_timer.interval(), 500)
            with patch("moonlyrics.windows.controls.atomic_write_text", wraps=native.controls.atomic_write_text) as write:
                self.language("ja")
                QTest.qWait(300)
                self.assertTrue(c.save_timer.isActive())
                c.fps.setCurrentIndex(c.fps.findData(120))
                self.assertGreater(c.save_timer.remainingTime(), 350)
                QTest.qWait(250)
                self.assertFalse(path.exists())
                QTest.qWait(300)
                write.assert_called_once()
            saved = normalized(json.loads(path.read_text(encoding="utf-8")))
            self.assertEqual((saved["language"], saved["fps"]), ("ja", 120))
            self.assertFalse(c.save_timer.isActive())

    def test_close_flushes_pending_settings_synchronously(self):
        c = self.control
        c.save_enabled = True
        with TemporaryDirectory() as folder, patch.object(native, "APP_DIR", Path(folder)), \
                patch.object(self.app, "quit"):
            c.change_lyric_offset(100)
            self.assertTrue(c.save_timer.isActive())
            path = Path(folder) / "settings.json"
            self.assertFalse(path.exists())
            c.close()
            self.assertFalse(c.save_timer.isActive())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["lyric_offset_ms"], 1100)

    def test_cache_clear_preserves_display_and_translates_async_feedback(self):
        document = Lyrics((LyricLine(1, "月光"), LyricLine(2, "별")), "酷狗", "Moon", "Luna")
        self.control.glass.view.set_lyrics(document)
        self.control.lyrics_worker = Mock()
        self.control.clear_lyrics_cache.setEnabled(True)
        previous = self.control.lyric_request
        self.control.clear_lyrics_cache.click()
        self.control.lyrics_worker.clear_cache.assert_called_once()
        self.assertFalse(self.control.clear_lyrics_cache.isEnabled())
        self.assertGreater(self.control.lyric_request, previous)
        self.assertIs(self.control.glass.view.lyrics, document)
        self.language("en")
        self.assertEqual(self.control.cache_status.text(), "Clearing lyric cache…")
        self.control.cache_cleared(True)
        self.assertTrue(self.control.clear_lyrics_cache.isEnabled())
        self.assertEqual(self.control.cache_status.text(), "Lyric cache cleared")
        self.control.cache_cleared(False)
        self.assertEqual(self.control.cache_status.text(), "Could not clear the cache; try again later")
        self.assertIs(self.control.glass.view.lyrics, document)
        self.control.lyrics_worker = None


if __name__ == "__main__":
    unittest.main()
