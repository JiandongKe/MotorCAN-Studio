"""Firmware file selection and flash status."""

from collections import deque
from datetime import datetime
from pathlib import Path
from time import monotonic

from can_flash import APP_END, APP_START, BOOT_BITRATE, TARGET_CHIP, FlashProgress

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSplitter, QVBoxLayout, QWidget,
)

from .theme import current_colors, set_style_property


class FlashPage(QWidget):
    flash_requested = Signal(str)

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.busy = False
        self.preflighting = False
        self.available = False
        self.started = None
        self.selected_path = None
        self.log_entries = deque(maxlen=500)
        self.sent = self.total = 0
        self.elapsed_timer = QTimer(self, interval=200)
        self.elapsed_timer.timeout.connect(self._elapsed)
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        files = QGroupBox("固件文件", objectName="compactModule")
        files_layout = QVBoxLayout(files)
        files_layout.setContentsMargins(8, 6, 8, 7)
        files_layout.setSpacing(5)
        self.path = QLineEdit(readOnly=True)
        self.path.setPlaceholderText("浏览或拖入 CCS 导出的 .hex 文件")
        self.path.setAccessibleName("固件 HEX 文件")
        self.path.setFixedHeight(30)
        files_layout.addWidget(self.path)
        self.file_info = QLabel("文件大小 —   ·   修改时间 —   ·   Intel HEX", objectName="muted", wordWrap=True)
        files_layout.addWidget(self.file_info)
        files_layout.addWidget(QLabel(f"目标芯片 {TARGET_CHIP}   ·   CAN {BOOT_BITRATE // 1000} kbit/s"))
        files_layout.addWidget(QLabel(f"Flash 应用区 0x{APP_START:08X}–0x{APP_END - 1:08X}"))
        work = QWidget()
        work_layout = QVBoxLayout(work)
        work_layout.setContentsMargins(0, 0, 0, 0)
        work_layout.setSpacing(6)
        work_layout.addWidget(files)

        operation = QGroupBox("烧录进度", objectName="compactModule")
        operation_layout = QVBoxLayout(operation)
        operation_layout.setContentsMargins(8, 6, 8, 7)
        operation_layout.setSpacing(5)
        self.status = QLabel("请选择 HEX 文件", textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        operation_layout.addWidget(self.status)
        transfer = QHBoxLayout()
        self.percent = QLabel("0%", objectName="flashPercent")
        self.bytes = QLabel("0 / — 字节", objectName="muted")
        transfer.addWidget(self.percent)
        transfer.addStretch()
        transfer.addWidget(self.bytes)
        operation_layout.addLayout(transfer)
        self.progress = QProgressBar(objectName="flashProgress", textVisible=False)
        self.progress.setAccessibleName("固件烧录进度")
        self.progress.setValue(0)
        self.progress.setFixedHeight(10)
        operation_layout.addWidget(self.progress)
        metrics = QHBoxLayout()
        self.elapsed = QLabel("—")
        self.crc = QLabel("—")
        self.application = QLabel("—")
        for title, value in (("烧录耗时", self.elapsed), ("CRC32", self.crc), ("应用通讯", self.application)):
            card = QWidget(objectName="flashMetric")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(7, 4, 7, 4)
            card_layout.setSpacing(2)
            card_layout.addWidget(QLabel(title, objectName="muted"))
            card_layout.addWidget(value)
            metrics.addWidget(card, 1)
        operation_layout.addLayout(metrics)
        self.hint = QLabel(objectName="muted")
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        operation_layout.addWidget(self.hint)
        work_layout.addWidget(operation)

        sidebar = QWidget()
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(6)
        actions = QGroupBox("操作按钮", objectName="compactModule")
        action_layout = QVBoxLayout(actions)
        action_layout.setContentsMargins(8, 6, 8, 8)
        action_layout.setSpacing(5)
        self.browse_button = QPushButton("浏览…")
        self.browse_button.clicked.connect(self.browse)
        self.flash_button = QPushButton("烧录", objectName="primary")
        self.flash_button.clicked.connect(self._request)
        for button in (self.browse_button, self.flash_button):
            button.setFixedHeight(32)
            action_layout.addWidget(button)
        sidebar_layout.addWidget(actions)

        steps = QGroupBox("烧录步骤", objectName="compactModule")
        step_layout = QVBoxLayout(steps)
        step_layout.setContentsMargins(8, 6, 8, 8)
        step_layout.setSpacing(3)
        self.step_names = ("校验 HEX", "目标确认", "查找 Bootloader", "准备 Flash 应用区",
                           "传输应用镜像", "校验 Flash CRC32", "镜像提交", "请求重启")
        self.steps = []
        for name in self.step_names:
            row = QHBoxLayout()
            icon = QLabel("○", objectName="flashStepIcon", alignment=Qt.AlignmentFlag.AlignCenter)
            icon.setFixedWidth(24)
            row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)
            description = QVBoxLayout()
            description.setSpacing(0)
            heading = QLabel(name, objectName="flashStepName")
            detail = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
            description.addWidget(heading)
            description.addWidget(detail)
            row.addLayout(description, 1)
            self.steps.append((icon, heading, detail))
            step_layout.addLayout(row)
        self.summary = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        step_layout.addWidget(self.summary)
        step_layout.addStretch()
        self.summary.hide()
        self.stage = -1
        self._show_steps()
        sidebar_layout.addWidget(steps, 1)

        log_box = QWidget(objectName="compactPanel")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(8, 6, 8, 8)
        log_layout.setSpacing(4)
        log_actions = QHBoxLayout()
        log_actions.addWidget(QLabel("烧录日志", objectName="moduleHeading"))
        log_actions.addStretch()
        self.copy_log = QPushButton("复制日志")
        self.copy_log.clicked.connect(lambda: QApplication.clipboard().setText(self.log.toPlainText()))
        self.clear_log = QPushButton("清空日志")
        self.clear_log.clicked.connect(self._clear_log)
        for button in (self.copy_log, self.clear_log):
            button.setFixedHeight(28)
            log_actions.addWidget(button)
        log_layout.addLayout(log_actions)
        self.log = QPlainTextEdit(readOnly=True, objectName="flashLog")
        self.log.setMinimumHeight(58)
        self.log.setMaximumBlockCount(500)
        log_layout.addWidget(self.log, 1)
        work_layout.addWidget(log_box, 1)
        self.splitter = QSplitter()
        self.splitter.setHandleWidth(6)
        self.splitter.setChildrenCollapsible(False)
        for content, minimum in ((work, 360), (sidebar, 216)):
            area = QScrollArea()
            area.setFrameShape(QFrame.Shape.NoFrame)
            area.setWidgetResizable(True)
            area.setMinimumWidth(minimum)
            area.setWidget(content)
            self.splitter.addWidget(area)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setSizes([1000, 280])
        layout.addWidget(self.splitter, 1)
        self.controls(False)

    def controls(self, available, hint=""):
        self.available = available
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
        self._buttons()

    def _buttons(self):
        locked = self.busy or self.preflighting
        self.browse_button.setEnabled(not locked)
        self.flash_button.setEnabled(self.available and self.selected_path is not None and not locked)

    def browse(self):
        if self.busy or self.preflighting:
            return
        directory = self.settings.value("flash/last_directory", "", type=str)
        path, _ = QFileDialog.getOpenFileName(self, "选择固件文件", directory, "Intel HEX (*.hex)")
        if path:
            self.select_file(path)

    def select_file(self, path):
        if self.busy or self.preflighting:
            return False
        file = Path(path)
        if file.suffix.lower() != ".hex" or not file.is_file():
            self.status.setText("请选择存在的本地 HEX 文件")
            return False
        file = file.absolute()
        try:
            info = file.stat()
        except OSError as error:
            self.status.setText(str(error))
            return False
        self.file_info.setText(f"{info.st_size:,} 字节   ·   修改于 {datetime.fromtimestamp(info.st_mtime):%Y-%m-%d %H:%M:%S}"
                               "   ·   Intel HEX")
        self.selected_path = file
        self.path.setText(file.name)
        self.path.setToolTip(str(file))
        self.settings.setValue("flash/last_directory", str(file.parent))
        self._reset_progress()
        self.status.setText("已选中固件，点击「烧录」开始。")
        self._buttons()
        return True

    def _drop_path(self, event):
        if self.busy or self.preflighting:
            return None
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            path = Path(urls[0].toLocalFile())
            if path.suffix.lower() == ".hex" and path.is_file():
                return path
        return None

    def dragEnterEvent(self, event):
        if self._drop_path(event) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        path = self._drop_path(event)
        if path is not None and self.select_file(path):
            event.acceptProposedAction()
        else:
            event.ignore()

    def _request(self):
        if self.flash_button.isEnabled():
            self.flash_requested.emit(str(self.selected_path))

    def _show_steps(self, failure=""):
        for index, (icon, heading, detail) in enumerate(self.steps):
            if index < self.stage:
                marker, text, tone = "✓", "已完成", "success"
            elif index == self.stage:
                marker, text, tone = ("×", failure, "error") if failure else ("▶", "正在执行", "focus")
            else:
                marker, text, tone = "○", "等待执行", "muted"
            icon.setText(marker)
            detail.setText(text)
            for label in (icon, heading, detail):
                set_style_property(label, "tone", tone)

    def _elapsed(self):
        if self.started is not None:
            self.elapsed.setText(f"{monotonic() - self.started:.1f} s")

    def _reset_progress(self):
        self.sent = self.total = 0
        self.stage = -1
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.percent.setText("0%")
        self.bytes.setText("0 / — 字节")
        for value in (self.elapsed, self.crc, self.application):
            value.setText("—")
        self.summary.hide()
        self._show_steps()
        set_style_property(self.status, "tone", "text")
        set_style_property(self.progress, "phase", "idle")

    def begin(self, *, preflight=False):
        self._reset_progress()
        self.started = monotonic()
        self.elapsed_timer.start()
        self._clear_log()
        self.preflighting = preflight
        self.busy = not preflight
        set_style_property(self.progress, "phase", "running")
        self.progress_update(FlashProgress("正在校验 HEX 文件。", stage=0, log=preflight))
        self._buttons()

    def dismiss_preflight(self):
        self.preflighting = False
        self.started = None
        self.elapsed_timer.stop()
        self._reset_progress()
        self.status.setText("未启动烧录。")
        self._buttons()

    def progress_update(self, progress):
        self.status.setText(progress.message)
        set_style_property(self.status, "tone", "warning" if progress.tone == "warning" else "text")
        if progress.stage is not None and progress.stage > self.stage:
            self.stage = progress.stage
            self._show_steps()
            if self.stage == 7:
                self.application.setText("等待重启确认")
        if progress.total is not None:
            self.total = progress.total
        if progress.sent is not None:
            self.sent = progress.sent
        if self.total:
            percent = self.sent * 100 // self.total
            self.progress.setValue(percent)
            self.percent.setText(f"{percent}%")
            self.bytes.setText(f"{self.sent:,} / {self.total:,} 字节")
        if progress.crc is not None:
            self.crc.setText(f"0x{progress.crc:08X} · 通过")
        if progress.log:
            self._append_log(progress.message, progress.tone)

    def finish(self, success, message, simulated=False):
        self.busy = False
        self.preflighting = False
        self.status.setText(message)
        tone = "success" if success else "error"
        set_style_property(self.status, "tone", tone)
        set_style_property(self.progress, "phase", "success" if success else "failed")
        if success:
            self.stage = len(self.steps)
            self.application.setText("模拟重启已确认" if simulated else "已恢复")
            self.summary.setText("✓ 模拟烧录完成\n模拟 Bootloader 已确认重启" if simulated else "✓ 升级完成\n应用程序通讯已恢复")
            set_style_property(self.summary, "tone", "success")
            self.summary.show()
        elif self.stage == 7:
            self.application.setText("未确认恢复")
        elif self.stage == 5 and self.crc.text() == "—":
            self.crc.setText("未确认通过")
        self._show_steps("" if success else message)
        self._append_log(message, tone)
        self.elapsed_timer.stop()
        self._elapsed()
        if self.started is not None:
            self._append_log(f"烧录耗时 {self.elapsed.text()}")
        self.started = None
        self._buttons()

    def _clear_log(self):
        self.log_entries.clear()
        self.log.clear()

    def _append_log(self, message, tone="text"):
        entry = datetime.now().strftime("%H:%M:%S"), message, tone
        self.log_entries.append(entry)
        scrollbar = self.log.verticalScrollBar()
        previous = scrollbar.value()
        follow = previous == scrollbar.maximum()
        cursor = QTextCursor(self.log.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self._insert_log(cursor, entry)
        scrollbar.setValue(scrollbar.maximum() if follow else previous)

    @staticmethod
    def _insert_log(cursor, entry):
        timestamp, message, tone = entry
        if not cursor.document().isEmpty():
            cursor.insertBlock()
        colors = current_colors()
        stamp_format = QTextCharFormat()
        stamp_format.setForeground(QColor(colors["muted"]))
        text_format = QTextCharFormat()
        text_format.setForeground(QColor(colors[tone]))
        cursor.insertText(f"{timestamp}  ", stamp_format)
        cursor.insertText(message, text_format)

    def refresh_theme(self):
        scrollbar = self.log.verticalScrollBar()
        previous = scrollbar.value()
        follow = previous == scrollbar.maximum()
        self.log.clear()
        cursor = QTextCursor(self.log.document())
        for entry in self.log_entries:
            self._insert_log(cursor, entry)
        scrollbar.setValue(scrollbar.maximum() if follow else previous)
