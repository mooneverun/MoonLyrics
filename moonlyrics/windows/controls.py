"""Settings controls, media transport, and playback synchronization."""

from dataclasses import replace
import json
import math

from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QApplication, QToolTip, QWidget

from .. import windows
from ..i18n import TEXTS, translate, translate_message
from ..lyric_picker import LyricPickerDialog
from ..playback import LyricClock, PlaybackSnapshot, STATUS_LABELS, format_time
from ..settings_content import POSITION_LABELS, SHORT_MODES
from ..settings_icons import settings_icon
from ..settings_ui import SettingsWindow, media_icon
from ..storage import atomic_write_text
from ..styles import APPEARANCE_MODES, DEFAULTS, LIMITS, LYRIC_SOURCES, PRESETS, STOREFRONTS, lyric_offset_seconds


class Controls(SettingsWindow):
    def __init__(self, settings, save=True, media=True):
        super().__init__()
        self.settings, self.save_enabled = settings, save
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(500)
        self.save_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.save_timer.timeout.connect(self.save_settings)
        self.setWindowTitle("MoonLyrics · 月光歌词设置")
        self.glass = windows.GlassWindow(settings)
        self.glass.failed.connect(self.failed)
        self.glass.capture_status_changed.connect(self.capture_status_changed)
        self.glass.media_command.connect(self.send_media_command)
        self.glass.view.tone_changed.connect(self.render_media_controls)
        self.media_command_busy = False
        self.error = None
        self.usage = windows.Usage()
        self.samples = []
        self.sliders = {}
        self.playback = PlaybackSnapshot()
        self.lyric_clock = LyricClock()
        self.media_reader = None
        self.lyrics_worker = None
        self.lyric_request = 0
        self.lyric_key = None
        self.lyric_duration = 0.
        self.lyric_choices = []
        self.lyric_dialog = None
        self.manual_request = None
        self.lyric_debounce = QTimer(self)
        self.lyric_debounce.setSingleShot(True)
        self.lyric_debounce.timeout.connect(lambda: self.request_lyrics(continuing=True))
        self.closing = False
        self.last_frames, self.last_sample_time = 0, windows.time.perf_counter()
        self.lyrics_message = "播放歌曲后自动匹配同步歌词"
        self.runtime_message = "拖动后方的网页或播放视频，可检验真实背景取样。"
        windows.build_settings(self, settings, media)
        self.sample_timer = QTimer(self)
        self.sample_timer.timeout.connect(lambda: self.sample(render=self.isVisible()))
        self.sample_timer.start(1000)
        primary = QApplication.primaryScreen()
        screen = primary.availableGeometry()
        self.restore_lyric_position(primary)
        self.resize(min(624, screen.width() - 60), min(992, screen.height() - 80))
        self.move(screen.left() + 40, max(screen.top() + 20, screen.bottom() - self.height() - 30))
        self.glass.settings_requested.connect(self.restore_settings)
        self.glass.position_changed.connect(self.lyric_dragged)
        self.media_timer = QTimer(self); self.media_timer.timeout.connect(self.advance_display)
        self.media_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.next_settings_refresh = 0.
        self.attach_glass(windows.GlassView, settings, self.glass.capture)
        self.glass.view.tone_changed.connect(self.sync_appearance)
        self.sync_appearance()
        self.prepare_translations()
        self.retranslate_ui()
        if media:
            self.lyrics_worker = windows.LyricsWorker(self, cache_dir=windows.APP_DIR / "cache" / "lyrics")
            self.lyrics_worker.result_ready.connect(self.accept_lyrics)
            self.lyrics_worker.candidates_ready.connect(self.accept_candidates)
            self.lyrics_worker.cache_cleared.connect(self.cache_cleared)
            self.lyrics_worker.start()
            self.media_reader = windows.AppleMusicReader(self)
            self.media_reader.snapshot_changed.connect(self.set_playback)
            self.media_reader.command_finished.connect(self.media_command_finished)
            self.media_reader.start()

    def ui_text(self, text, **values):
        return translate(self.settings["language"], text, **values)

    def prepare_translations(self):
        # Bind only static UI text; never translate song titles or replace live status with initial text.
        dynamic = (self.track_title, self.track_details, self.media_status, self.lyrics_status,
                   self.lyric_timing, self.stats, self.timing, self.capture_backend, self.hardware,
                   self.status, self.pause, self.cache_status,
                   self.material_description,self.appearance_caption,self.reserve_source,self.position_label,self.runtime_summary)
        self.text_bindings = []
        objects = [self, self.glass] + self.findChildren(QWidget) + self.findChildren(QAction)
        for obj in objects:
            for getter, setter in (("text", "setText"), ("toolTip", "setToolTip"),
                                   ("accessibleName", "setAccessibleName"), ("windowTitle", "setWindowTitle")):
                if obj in dynamic and getter == "text":
                    continue
                read, write = getattr(obj, getter, None), getattr(obj, setter, None)
                if callable(read) and callable(write) and read() in TEXTS:
                    self.text_bindings.append((write, read()))

    def language_changed(self):
        self.settings["language"] = self.language.currentData()
        self.schedule_save()
        self.retranslate_ui()

    def font_changed(self, font):
        self.settings["lyric_font"] = font.family()
        self.schedule_save()
        self.glass.view.lyric_image_key = None
        self.glass.view.update()
        self.update_playback_display(update_settings=False)

    def appearance_changed(self):
        self.settings["appearance_mode"] = self.appearance.currentData()
        self.schedule_save()
        for mode, button in self.appearance_buttons.items():
            button.setChecked(mode == self.settings["appearance_mode"])
        self.glass.view.update_appearance()
        self.sync_appearance()

    def sync_appearance(self):
        if self.settings_backdrop:
            self.settings_backdrop.view.set_night(self.glass.view.night)
        if self.night != self.glass.view.night or not self.styleSheet():
            self.apply_appearance(self.glass.view.night)
        if self.lyric_dialog is not None:
            self.lyric_dialog.sync(self.night, self.settings["language"])
        if hasattr(self,'appearance_caption'):
            mode='夜间' if self.night else '日间'
            text='系统当前为{mode}' if self.settings['appearance_mode']=='system' else '歌词条与设置面板使用{mode}外观'
            self.appearance_caption.setText(self.ui_text(text,mode=self.ui_text(mode)))
            self.update_ui_icons()

    def retranslate_ui(self):
        for setter, source in self.text_bindings:
            setter(self.ui_text(source))
        self.material_description.setText(self.ui_text(PRESETS["rich"]["description"]))
        for mode, button in self.appearance_buttons.items():
            button.setText(self.ui_text(SHORT_MODES[mode]))
        group=self.appearance_buttons['day'].parentWidget()
        group.setFixedWidth(max(252,sum(button.sizeHint().width() for button in self.appearance_buttons.values())+16))
        choices = [(self.storefront, STOREFRONTS), (self.appearance, APPEARANCE_MODES)]
        choices += [(choice, LYRIC_SOURCES) for choice in self.source_choices]
        for combo, labels in choices:
            blocked = combo.blockSignals(True)
            for index in range(combo.count()):
                key = combo.itemData(index)
                combo.setItemText(index, self.ui_text(labels[key]))
            combo.blockSignals(blocked)
        for position, choice in enumerate(self.source_choices):
            choice.setAccessibleName(self.ui_text("第 {position} 优先歌词源", position=position + 1))
        self.version_label.setText(windows.__version__)
        self.version_label.setToolTip(self.ui_text("版本：{version}",version=windows.__version__))
        self.update_reserve_source()
        self.sync_appearance()
        self.cache_status.setText(self.ui_text(getattr(self, "cache_message", "成功匹配的歌词会自动缓存，下次播放直接读取。")))
        self.lyric_timing.setText(self.offset_label())
        self.sync_lyric_position()
        self.set_lyrics_status(self.lyrics_message)
        document = self.glass.view.lyrics
        if document is not None:
            self.lyrics_status.setToolTip(f"{document.title} — {document.artist} · {self.ui_text(document.source)}")
        self.render_runtime_status()
        self.pause.setText(self.ui_text("重试刷新" if self.error else "继续刷新" if self.glass.paused else "暂停刷新"))
        self.update_track_labels()
        self.update_playback_display()
        self.render_stats()
        self.render_media_controls()

    def render_media_controls(self):
        if self.glass.media_dark != self.glass.view.dark_text:
            self.glass.media_dark = self.glass.view.dark_text
            self.glass.media_icons = {name: media_icon(name, self.glass.media_dark)
                                      for name in ("previous", "play", "pause", "next")}
        playing = self.playback.status == "playing"
        for action, button in self.glass.media_buttons.items():
            label = {"previous": "上一曲", "toggle": "暂停" if playing else "播放", "next": "下一曲"}[action]
            button.setAccessibleName(self.ui_text(label)); button.setToolTip(self.ui_text(label))
            button.setEnabled(bool(self.media_reader) and not self.closing and not self.media_command_busy
                              and action in self.playback.controls)
            button.setIcon(self.glass.media_icons[("pause" if playing else "play") if action == "toggle" else action])
            if hasattr(self, "settings_media_buttons"):
                other = self.settings_media_buttons[action]
                other.setAccessibleName(button.accessibleName()); other.setToolTip(button.toolTip())
                other.setEnabled(button.isEnabled())
                name=("pause" if playing else "play") if action=="toggle" else ("skip-back" if action=="previous" else "skip-forward")
                other.setIcon(settings_icon(name,'#1d1d1f' if self.glass.view.dark_text else '#f5f5f7'))

    def send_media_command(self, action):
        if self.closing or self.media_command_busy or action not in self.playback.controls:
            return
        if self.media_reader and self.media_reader.request_command(action):
            self.media_command_busy = True
            self.render_media_controls()
        else:
            self.media_command_finished(action, "播放控制暂不可用，请稍后重试")

    def media_command_finished(self, action, message):
        if self.closing:
            return
        self.media_command_busy = False
        self.runtime_message = message or "播放控制已发送"
        self.render_runtime_status()
        self.render_media_controls()
        if message and self.glass.isVisible():
            QToolTip.showText(self.glass.mapToGlobal(QPoint(self.glass.width() // 2, self.glass.height() + 8)),
                              self.ui_text(message), self.glass)

    def update_track_labels(self):
        self.track_title.setText(self.playback.title or self.ui_text("等待 Apple Music"))
        self.track_details.setText(" · ".join(value for value in (self.playback.artist, self.playback.album) if value)
                                   or self.ui_text("打开 Apple Music 并播放一首歌曲"))
        self.track_title.setToolTip(self.track_title.text());self.track_details.setToolTip(self.track_details.text())

    def set_lyrics_status(self, message):
        self.lyrics_message = message
        self.lyrics_status.setText(translate_message(self.settings["language"], message))
        self.lyrics_status.setToolTip(self.lyrics_status.text())

    def clear_cache(self):
        if self.lyrics_worker is None:
            return
        self.lyric_debounce.stop()
        self.lyric_request += 1
        self.manual_request = None
        self.lyric_choices = []
        if self.lyric_dialog is not None:
            self.lyric_dialog.reject()
        self.clear_lyrics_cache.setEnabled(False)
        self.cache_message = "正在清空歌词缓存…"
        self.cache_status.setText(self.ui_text(self.cache_message))
        self.lyrics_worker.clear_cache()

    def cache_cleared(self, success):
        if self.closing:
            return
        self.clear_lyrics_cache.setEnabled(True)
        self.cache_message = "歌词缓存已清空" if success else "缓存暂时无法清空，请稍后重试"
        self.cache_status.setText(self.ui_text(self.cache_message))
        if self.glass.view.lyrics is None:
            self.set_lyrics_status("可点击重新匹配获取当前歌曲的歌词")

    def render_runtime_status(self):
        message = translate_message(self.settings["language"], self.error or self.runtime_message)
        self.status.setText(self.ui_text("已停止刷新：{message}", message=message) if self.error else message)

    def restore_lyric_position(self, primary):
        x, y = self.settings.get("lyric_x"), self.settings.get("lyric_y")
        if x is None or y is None:
            self.place_lyrics(4, screen=primary)
            return
        center_x, center_y = x + (self.glass.width() - 1) // 2, y + (self.glass.height() - 1) // 2
        screens = QApplication.screens() or [primary]
        # Compare as Python ints so even corrupted, oversized coordinates can be clamped.
        def distance(bounds, px, py):
            dx = max(bounds.left() - px, 0, px - bounds.right())
            dy = max(bounds.top() - py, 0, py - bounds.bottom())
            return dx * dx + dy * dy

        def screen_distance(bounds):
            center = distance(bounds, center_x, center_y)
            origin = distance(bounds, x, y)
            return center != 0, origin != 0, center, origin

        bounds = min((screen.availableGeometry() for screen in screens), key=screen_distance)
        self.glass.fit_position(x, y, bounds)
        self.remember_lyric_position(self.settings.get("lyric_position"))

    def place_lyrics(self, position, *, screen=None):
        screen = screen or self.lyric_screen()
        bounds = screen.availableGeometry()
        space_x = max(0, bounds.width() - self.settings["width"])
        space_y = max(0, bounds.height() - self.settings["height"])
        margin_x, margin_y = min(24, space_x // 2), min(24, space_y // 2)
        x = (margin_x, space_x // 2, space_x - margin_x)[position % 3]
        y = (margin_y, space_y - margin_y)[position // 3]
        self.glass.fit_position(bounds.left() + x, bounds.top() + y, bounds)
        self.glass.ensure_topmost(force=True)
        self.remember_lyric_position(position)

    def lyric_screen(self):
        return (QApplication.screenAt(self.glass.frameGeometry().center())
                or self.glass.screen() or QApplication.primaryScreen())

    def lyric_size_changed(self, field, value):
        self.settings[field] = value
        if field == "lyric_font_size":
            self.glass.view.lyric_image_key = None
            self.glass.view.update()
            self.schedule_save()
            self.update_playback_display(update_settings=False)
            return
        position = self.settings.get("lyric_position")
        if position is None:
            self.glass.fit_position(self.glass.x(), self.glass.y(), self.lyric_screen().availableGeometry())
            self.remember_lyric_position(None)
        else:
            self.place_lyrics(position)
        self.schedule_save()
        self.glass.refresh()
        self.update_playback_display(update_settings=False)

    def lyric_dragged(self, x, y):
        self.remember_lyric_position(None, x=x, y=y)

    def remember_lyric_position(self, position, *, x=None, y=None):
        self.settings.update(lyric_position=position, lyric_x=self.glass.x() if x is None else x,
                             lyric_y=self.glass.y() if y is None else y)
        self.sync_lyric_position()
        self.schedule_save()

    def sync_lyric_position(self):
        position = self.settings.get("lyric_position")
        for slot, button in enumerate(self.position_buttons):
            button.setAutoExclusive(False)
            button.setChecked(slot == position)
            button.setAutoExclusive(True)
        label = (self.ui_text("自定义位置") if position is None
                 else self.ui_text("屏幕{position}", position=self.ui_text(POSITION_LABELS[position])))
        self.position_label.setText(label)
        self.update_ui_icons()

    def minimize_settings(self):
        if not self.closing:
            self.hide()

    def finish_minimize(self):
        # A queued minimize must not hide Settings after a restore request.
        if not self.closing and self.isMinimized():
            self.hide()

    def restore_settings(self):
        if not self.closing:
            self.showNormal(); self.raise_(); self.activateWindow()
            self.update_playback_display()
            self.render_stats()
            self.glass.ensure_topmost(force=True)

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and self.isMinimized()
                and hasattr(self, "glass")):
            QTimer.singleShot(0, self.finish_minimize)

    def set_playback(self, snapshot):
        if self.closing:
            return
        if snapshot.status == "playing" and self.playback.status != "playing":
            self.glass.ensure_topmost(force=True)
            if self.glass.retry_delay:
                self.glass.refresh()
        self.playback = snapshot
        was_active = self.glass.playback_active
        self.glass.playback_active = snapshot.status == "playing"
        self.glass.update_refresh_schedule(wake=self.glass.playback_active and not was_active)
        self.render_media_controls()
        self.lyric_clock.update(snapshot)
        self.update_track_labels()
        self.media_status.setToolTip(snapshot.message)
        if (self.matching_key(snapshot) != self.lyric_key
                or snapshot.duration > 0 and abs(snapshot.duration - self.lyric_duration) > 1.):
            self.request_lyrics(defer=True)
        self.update_playback_display(update_settings=self.isVisible())

    def storefront_changed(self):
        self.settings["storefront"] = self.storefront.currentData()
        self.schedule_save()
        self.request_lyrics(force=True)

    def source_order_changed(self, position):
        order = list(self.settings["lyric_source_order"])
        selected = self.source_choices[position].currentData()
        if selected in order:
            previous = order.index(selected)
            order[previous], order[position] = order[position], selected
        else:
            order[position] = selected
        self.settings["lyric_source_order"] = tuple(order)
        self.schedule_save()
        for choice, source in zip(self.source_choices, order):
            blocked = choice.blockSignals(True)
            choice.setCurrentIndex(choice.findData(source))
            choice.blockSignals(blocked)
        self.update_reserve_source()
        self.request_lyrics(force=True)

    def update_reserve_source(self):
        reserved=[name for key,name in LYRIC_SOURCES.items() if key not in self.settings['lyric_source_order']]
        self.reserve_source.setText(self.ui_text('{source} 备用',source=' / '.join(self.ui_text(name) for name in reserved)))

    def matching_key(self, snapshot):
        text = lambda value: " ".join(value.split()).casefold()
        identity = (snapshot.source, text(snapshot.title), text(snapshot.artist), text(snapshot.album), self.settings["storefront"])
        duration = snapshot.duration
        if duration <= 0 and self.lyric_key and self.lyric_key[:5] == identity:
            duration = self.lyric_duration
        ready = bool(snapshot.title and snapshot.artist and duration > 0 and snapshot.status != "changing")
        return (*identity, ready)

    def request_lyrics(self, force=False, defer=False, *, continuing=False):
        if self.closing:
            return
        self.lyric_debounce.stop()
        snapshot = self.playback
        self.lyric_key = self.matching_key(snapshot)
        self.lyric_duration = snapshot.duration if snapshot.duration > 0 else (self.lyric_duration if self.lyric_key[-1] else 0.)
        self.lyric_request += 1
        self.manual_request = None
        self.lyric_choices = []
        if self.lyric_dialog is not None and not continuing:
            self.lyric_dialog.reject()
        self.glass.view.set_lyrics(None)
        self.update_animation_schedule()
        valid = self.lyric_key[-1]
        self.retry_lyrics.setEnabled(valid and self.lyrics_worker is not None)
        self.pick_lyrics.setEnabled(valid and self.lyrics_worker is not None)
        self.lyrics_status.setToolTip("")
        self.set_lyrics_status(("等待歌曲信息稳定…" if defer else "正在匹配歌词…") if valid else "等待完整的歌曲信息")
        track = windows.Track(snapshot.title, snapshot.artist, snapshot.album, self.lyric_duration) if valid else None
        if self.lyrics_worker is not None:
            self.lyrics_worker.request(self.lyric_request, None if defer else track, self.settings["storefront"], force,
                                       self.settings["lyric_source_order"])
        if defer and valid:
            self.lyric_debounce.start(600)

    def current_lyric_track(self):
        snapshot = self.playback
        if not self.matching_key(snapshot)[-1]:
            return None
        return windows.Track(snapshot.title, snapshot.artist, snapshot.album, snapshot.duration or self.lyric_duration)

    def open_lyric_picker(self):
        track = self.current_lyric_track()
        if self.closing or track is None or self.lyrics_worker is None:
            return
        if self.lyric_dialog is not None:
            self.lyric_dialog.raise_()
            self.lyric_dialog.activateWindow()
            return
        dialog = LyricPickerDialog(self, track, self.lyric_choices)
        self.lyric_dialog = dialog
        if self.manual_request:
            dialog.set_status(self.manual_request[2], busy=True)
        dialog.search_requested.connect(lambda keyword: self.request_manual_lyrics("search_manual", keyword))
        dialog.candidate_selected.connect(lambda choice: self.request_manual_lyrics("select_candidate", choice))
        dialog.file_selected.connect(lambda path: self.request_manual_lyrics("import_local", path))
        dialog.finished.connect(self.finish_lyric_picker)
        dialog.show()

    def finish_lyric_picker(self):
        dialog, self.lyric_dialog = self.lyric_dialog, None
        if dialog is not None:
            dialog.deleteLater()

    def request_manual_lyrics(self, command, value):
        track = self.current_lyric_track()
        if self.closing or track is None or self.lyric_dialog is None or self.lyrics_worker is None:
            return
        self.lyric_debounce.stop()
        self.lyric_request += 1
        status = {"search_manual": "正在搜索候选歌词…", "select_candidate": "正在获取所选歌词…",
                  "import_local": "正在导入歌词…"}
        self.manual_request = command, value, status[command]
        self.lyric_dialog.set_status(status[command], busy=True)
        order = self.settings["lyric_source_order"]
        if command == "search_manual":
            self.lyrics_worker.search_manual(self.lyric_request, value, order)
        else:
            getattr(self.lyrics_worker, command)(self.lyric_request, track, self.settings["storefront"], order, value)

    def accept_candidates(self, request_id, choices):
        if self.closing or request_id != self.lyric_request:
            return
        searched = self.manual_request is not None and self.manual_request[0] == "search_manual"
        if searched:
            self.manual_request = None
            if self.glass.view.lyrics is None:
                self.set_lyrics_status("可点击重新匹配获取当前歌曲的歌词")
                self.update_playback_display()
        self.lyric_choices = choices
        if self.lyric_dialog is not None:
            self.lyric_dialog.set_choices(choices, searched=searched)

    def accept_lyrics(self, request_id, document, message):
        if self.closing or request_id != self.lyric_request:
            return
        manual, self.manual_request = self.manual_request, None
        if manual and document is None:
            if self.lyric_dialog is not None:
                self.lyric_dialog.set_status(message)
            if not self.glass.view.lyrics:
                self.set_lyrics_status(message)
                self.update_playback_display()
            return
        if manual:
            command, value, _ = manual
            if command == "select_candidate":
                self.lyric_choices = [replace(value, reason="selected")] + [
                    replace(choice, reason="search_result") if choice.reason == "selected" else choice
                    for choice in self.lyric_choices if choice != value]
            elif command == "import_local":
                self.lyric_choices = []
            if self.lyric_dialog is not None:
                self.lyric_dialog.accept()
        self.set_lyrics_status(message)
        self.glass.view.set_lyrics(document, self.lyric_clock.position_at() + lyric_offset_seconds(self.settings))
        if document is not None:
            self.lyrics_status.setToolTip(f"{document.title} — {document.artist} · {self.ui_text(document.source)}")
        self.update_playback_display()

    def offset_label(self):
        offset = (self.settings["lyric_offset_ms"] - DEFAULTS["lyric_offset_ms"]) / 1000
        return self.ui_text("提前 {seconds:.1f} 秒" if offset > 0 else "延后 {seconds:.1f} 秒", seconds=abs(offset)) if offset else self.ui_text("标准")

    def change_lyric_offset(self, delta):
        lo, hi = LIMITS["lyric_offset_ms"]
        self.settings["lyric_offset_ms"] = max(lo, min(hi, self.settings["lyric_offset_ms"] + delta))
        self.schedule_save()
        self.lyric_timing.setText(self.offset_label())
        self.update_playback_display()

    def update_animation_schedule(self):
        if self.playback.status != "playing":
            self.media_timer.stop()
            return
        interval = 100
        delay = self.glass.view.lyric_animation_delay()
        rate = self.playback.rate
        if delay == 0 and rate > 0:
            interval = max(8, round(1000 / self.settings["fps"]))
        elif delay is not None and rate > 0:
            # Allow for the lyric clock's small forward correction when waking for a cue.
            interval = min(interval, max(1, math.ceil(1000 * delay / (1.15 * rate))))
        if not self.media_timer.isActive() or self.media_timer.interval() != interval:
            self.media_timer.start(interval)

    def advance_display(self):
        now = windows.time.monotonic()
        update_settings = self.isVisible() and now >= self.next_settings_refresh
        if update_settings:
            self.next_settings_refresh = now+.1
        self.update_playback_display(update_settings=update_settings)

    def update_playback_display(self, *, update_settings=True):
        snapshot = self.playback
        offset = lyric_offset_seconds(self.settings)
        self.glass.view.set_lyric_time(self.lyric_clock.position_at() + offset,
                                      snapshot.duration + offset if snapshot.duration > 0 else None)
        self.update_animation_schedule()
        if not update_settings and self.glass.view.lyrics is not None:
            return
        position = snapshot.position_at()
        state = self.ui_text(STATUS_LABELS.get(snapshot.status, "等待播放"))
        timing = format_time(position) + " / " + (format_time(snapshot.duration) if snapshot.duration else "--:--")
        if update_settings:
            self.media_status.setText(state); self.media_time.setText(timing)
            self.media_progress.setValue(round(position / snapshot.duration * 1000) if snapshot.duration else 0)
        primary = " — ".join(value for value in (snapshot.title, snapshot.artist) if value) or state
        secondary = timing + " · " + self.lyrics_status.text() if snapshot.title else self.ui_text("播放音乐后显示歌曲与进度")
        if (primary, secondary) != (self.glass.view.primary_text, self.glass.view.secondary_text):
            self.glass.view.primary_text, self.glass.view.secondary_text = primary, secondary
            self.glass.view.update()

    def fps_changed(self):
        self.settings["fps"] = self.fps.currentData()
        self.schedule_save()
        self.glass.update_refresh_schedule(wake=True)
        self.update_animation_schedule()

    def toggle_pause(self):
        self.glass.paused = not self.glass.paused
        if self.glass.paused:
            self.glass.timer.stop()
        else:
            if self.error:
                self.capture_status_changed(bool(self.glass.retry_delay))
            self.glass.protect()
        self.pause.setText(self.ui_text("重试刷新" if self.error else "继续刷新" if self.glass.paused else "暂停刷新"))

    def capture_status_changed(self, retrying):
        self.error = None
        self.runtime_message = "桌面取样暂时不可用，正在自动恢复…" if retrying else "桌面取样已恢复。"
        self.render_runtime_status()
        self.status.setObjectName("secondary")
        self.status.style().unpolish(self.status); self.status.style().polish(self.status)

    def failed(self, message):
        self.error = message
        self.render_runtime_status()
        self.status.setObjectName("errorStatus")
        self.status.style().unpolish(self.status); self.status.style().polish(self.status)
        self.pause.setText(self.ui_text("重试刷新"))

    def sample(self, *, render=True):
        self.glass.ensure_topmost()
        self.glass.view.update_appearance()
        self.sync_appearance()
        cpu, memory = self.usage.read()
        now = windows.time.perf_counter(); view = self.glass.view
        fps = (view.frames - self.last_frames) / max(.01, now - self.last_sample_time)
        self.last_frames, self.last_sample_time = view.frames, now
        sample = dict(cpu=cpu, memory_mb=memory, fps=fps, capture_ms=view.capture_ms, gpu_ms=view.gpu_ms)
        self.samples.append(sample)
        self.samples = self.samples[-120:]
        if render:
            self.render_stats()

    def render_stats(self):
        view = self.glass.view
        backend = "Windows 图形捕获（WGC）" if self.glass.capture.backend_name == "wgc" else "Windows 放大镜"
        self.capture_backend.setText(self.ui_text("取样后端：{backend}", backend=self.ui_text(backend)))
        if not self.samples:
            self.stats.setText(self.ui_text("正在测量 CPU、内存与实际帧率…"))
            self.hardware.setText(self.ui_text("正在识别显卡…"))
            return
        sample = self.samples[-1]
        self.runtime_summary.setText('CPU {cpu:.1f}% · {memory_mb:.0f} MB · {fps:.0f} FPS'.format(**sample))
        self.stats.setText(self.ui_text("CPU  {cpu:.2f}%     内存  {memory_mb:.1f} MB     实际帧率  {fps:.1f} FPS", **sample))
        gpu = "—" if view.gpu_ms is None else f"{view.gpu_ms:.2f} ms"
        self.timing.setText(self.ui_text("桌面取样  {capture_ms:.2f} ms / 帧     GPU 材质绘制  {gpu}", capture_ms=view.capture_ms, gpu=gpu))
        self.hardware.setText(self.ui_text("显卡：{renderer}", renderer=self.ui_text(view.renderer)))

    def schedule_save(self):
        if self.save_enabled and not self.closing:
            self.save_timer.start()

    def save_settings(self):
        if self.save_enabled:
            try:
                atomic_write_text(windows.APP_DIR / "settings.json", json.dumps(self.settings, ensure_ascii=False))
            except OSError:
                windows.LOG.exception("Settings save failed")

    def closeEvent(self, event):
        self.closing = True
        self.save_timer.stop()
        self.render_media_controls()
        self.lyric_debounce.stop()
        readers = [reader for reader in (self.media_reader, self.lyrics_worker) if reader is not None]
        for reader in readers:
            reader.stop()
        if any(not reader.wait(100) for reader in readers):
            self.set_lyrics_status("正在结束后台请求…")
            event.ignore(); QTimer.singleShot(100, self.close)
            return
        self.media_timer.stop()
        self.sample_timer.stop()
        self.glass.close()
        self.save_settings()
        super().closeEvent(event)
        QApplication.instance().quit()
