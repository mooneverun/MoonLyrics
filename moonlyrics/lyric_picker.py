"""Choose synchronized lyrics for the current track."""

from html import escape

from PyQt6 import sip
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QPushButton, QVBoxLayout)

from .i18n import translate
from .settings_ui import native_window_theme


class LyricPickerDialog(QDialog):
    search_requested = pyqtSignal(str)
    candidate_selected = pyqtSignal(object)
    file_selected = pyqtSignal(str)

    def __init__(self, parent, track, choices=()):
        super().__init__(parent)
        self.language = parent.settings["language"]
        self.appearance_key = None
        self.choices = []
        self.busy = False
        self.status_text = ""
        self.resize(620, 440)
        self.keyword = QLineEdit(f"{track.artist} {track.title}".strip())
        self.keyword.setMaxLength(256)
        self.search_button = QPushButton()
        self.import_button = QPushButton()
        search_row = QHBoxLayout()
        search_row.addWidget(self.keyword, 1)
        search_row.addWidget(self.search_button)
        search_row.addWidget(self.import_button)
        self.candidates = QListWidget()
        self.candidates.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.apply_button = QPushButton()
        self.apply_button.setAutoDefault(False)
        self.search_button.setAutoDefault(False)
        self.import_button.setAutoDefault(False)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(self.apply_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)
        layout.addLayout(search_row)
        layout.addWidget(self.candidates, 1)
        layout.addWidget(self.status)
        layout.addLayout(actions)
        self.keyword.returnPressed.connect(self.search)
        self.keyword.textChanged.connect(self.update_actions)
        self.search_button.clicked.connect(self.search)
        self.import_button.clicked.connect(self.choose_file)
        self.apply_button.clicked.connect(self.apply)
        self.candidates.itemDoubleClicked.connect(self.apply)
        self.candidates.currentRowChanged.connect(self.update_actions)
        self.set_choices(choices)
        self.sync(parent.night, self.language)

    def tr_text(self, text):
        return translate(self.language, text)

    def sync(self, night, language):
        key = night, language
        if key == self.appearance_key:
            return
        self.appearance_key = key
        self.language = language
        self.setWindowTitle(self.tr_text("选择歌词"))
        self.keyword.setPlaceholderText(self.tr_text("输入歌曲名或歌手"))
        self.keyword.setAccessibleName(self.keyword.placeholderText())
        self.search_button.setText(self.tr_text("搜索"))
        self.import_button.setText(self.tr_text("导入本地 LRC"))
        self.apply_button.setText(self.tr_text("应用所选歌词"))
        self.candidates.setAccessibleName(self.tr_text("候选歌词"))
        self.status.setText(self.tr_text(self.status_text))
        for index, choice in enumerate(self.choices):
            self.format_item(self.candidates.item(index), choice)
        palette = self.parentWidget().palette()
        self.setPalette(palette)
        base = palette.color(QPalette.ColorRole.Window).name()
        border = "#42454d" if night else "#c1cad3"
        control = "#292c33" if night else "#f7f9fc"
        self.setStyleSheet(f"""
            QDialog {{ background: {base}; }}
            QLineEdit, QListWidget, QPushButton {{
                border: 1px solid {border}; border-radius: 8px; background: {control};
            }}
            QLineEdit, QPushButton {{ padding: 7px 10px; }}
            QPushButton:hover:enabled, QLineEdit:focus {{ border-color: palette(highlight); }}
            QListWidget {{ padding: 4px; }}
            QListWidget::item {{ padding: 6px 8px; }}
        """)
        native_window_theme(int(self.winId()), night)

    def format_item(self, item, choice):
        minutes, seconds = divmod(round(choice.duration), 60)
        duration = f"{minutes}:{seconds:02d}" if choice.duration > 0 else ""
        status = {"selected": "当前已选", "search_result": "搜索结果"}.get(choice.reason, "待人工确认")
        details = (choice.album, duration, self.tr_text(choice.provider_label), self.tr_text(status))
        text = f"{choice.title} — {choice.artist}\n" + " · ".join(value for value in details if value)
        item.setText(text)
        item.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>")

    def set_choices(self, choices, *, searched=False):
        self.choices = choices
        self.candidates.clear()
        for choice in choices:
            item = QListWidgetItem(self.candidates)
            self.format_item(item, choice)
        if choices:
            self.candidates.setCurrentRow(0)
        self.set_status("" if choices else ("未找到候选歌词" if searched else "搜索候选歌词或导入文件"))

    def set_status(self, text, *, busy=False):
        self.status_text, self.busy = text, busy
        self.status.setText(self.tr_text(text))
        self.update_actions()

    def update_actions(self):
        self.search_button.setEnabled(not self.busy and bool(self.keyword.text().strip()))
        self.import_button.setEnabled(not self.busy)
        self.candidates.setEnabled(not self.busy)
        self.apply_button.setEnabled(not self.busy and self.candidates.currentRow() >= 0)

    def search(self):
        if self.search_button.isEnabled():
            self.search_requested.emit(self.keyword.text().strip())

    def apply(self):
        if self.apply_button.isEnabled():
            self.candidate_selected.emit(self.choices[self.candidates.currentRow()])

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, self.tr_text("导入本地 LRC"), "",
                                             self.tr_text("同步歌词文件 (*.lrc *.yrc *.krc)"))
        if path and not sip.isdeleted(self) and self.isVisible():
            self.file_selected.emit(path)
