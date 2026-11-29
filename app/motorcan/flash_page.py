"""Firmware file selection and flash status."""

from pathlib import Path
from datetime import datetime
from time import monotonic

from can_flash import APP_START, APP_END, BOOT_BITRATE

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QVBoxLayout, QWidget,
)


class FlashPage(QWidget):
    flash_requested = Signal(str)

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.busy = False
        self.available = False
        self.started = None
        self.selected_path = None
        self.log_directory = None
        self.elapsed_timer = QTimer(self, interval=200)
        self.elapsed_timer.timeout.connect(self._elapsed)
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        files = QGroupBox("固件文件")
        files_layout = QVBoxLayout(files)
        drop_area = QLabel("将 Intel HEX 文件拖到这里")
        drop_area.setObjectName("muted")
        drop_area.setAlignment(Qt.AlignmentFlag.AlignCenter)
        drop_area.setFrameShape(QFrame.Shape.StyledPanel)
        drop_area.setMinimumHeight(72)
        files_layout.addWidget(drop_area)

        file_row = QHBoxLayout()
        self.path = QLineEdit(readOnly=True)
        self.path.setPlaceholderText("选择 CCS 导出的 .hex 文件")
        self.path.setAccessibleName("固件 HEX 文件")
        file_row.addWidget(self.path, 1)
        self.browse_button = QPushButton("浏览…")
        self.browse_button.clicked.connect(self.browse)
        file_row.addWidget(self.browse_button)
        files_layout.addLayout(file_row)
        self.file_info = QLabel("未选择文件", objectName="muted")
        files_layout.addWidget(self.file_info)
        files_layout.addWidget(QLabel(f"TMS320F280039C · 应用区 0x{APP_START:08X}–0x{APP_END - 1:08X} · {BOOT_BITRATE // 1000} kbit/s"))
        work = QWidget()
        work_layout = QVBoxLayout(work)
        work_layout.setContentsMargins(0, 0, 0, 0)
        work_layout.addWidget(files)

        operation = QGroupBox("烧录进度")
        operation_layout = QVBoxLayout(operation)
        action_row = QHBoxLayout()
        self.flash_button = QPushButton("烧录")
        self.flash_button.setObjectName("primary")
        self.flash_button.clicked.connect(self._request)
        action_row.addWidget(self.flash_button)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("固件烧录进度")
        self.progress.setValue(0)
        action_row.addWidget(self.progress, 1)
        operation_layout.addLayout(action_row)

        self.status = QLabel("请选择 HEX 文件")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        operation_layout.addWidget(self.status)
        self.hint = QLabel(objectName="muted")
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        operation_layout.addWidget(self.hint)
        work_layout.addWidget(operation)
        self.elapsed = QLabel("耗时 —")
        operation_layout.addWidget(self.elapsed)
        steps = QGroupBox("烧录步骤")
        step_layout = QVBoxLayout(steps)
        self.step_names = ("校验 HEX", "目标确认", "查找 Bootloader", "准备 Flash 应用区",
                           "传输应用镜像", "校验 Flash CRC32", "镜像提交", "请求重启")
        self.steps = [QLabel() for _ in self.step_names]
        for step in self.steps:
            step_layout.addWidget(step)
        step_layout.addStretch()
        self.stage = -1
        self._show_steps()
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(500)
        work_layout.addWidget(self.log, 1)
        self.splitter = QSplitter()
        self.splitter.addWidget(work)
        self.splitter.addWidget(steps)
        self.splitter.setCollapsible(0, False)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setSizes([1020, 270])
        layout.addWidget(self.splitter, 1)
        self.controls(False)

    def controls(self, available, hint=""):
        self.available = available
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))
        self._buttons()

    def _buttons(self):
        self.browse_button.setEnabled(not self.busy)
        self.flash_button.setEnabled(self.available and bool(self.path.text()) and not self.busy)

    def browse(self):
        if self.busy:
            return
        directory = self.settings.value("flash/last_directory", "", type=str)
        path, _ = QFileDialog.getOpenFileName(self, "选择固件文件", directory, "Intel HEX (*.hex)")
        if path:
            self.select_file(path)

    def select_file(self, path):
        if self.busy:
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
        self.file_info.setText(f"{file.name}   ·   {info.st_size:,} 字节   ·   "
                               f"{datetime.fromtimestamp(info.st_mtime):%Y-%m-%d %H:%M:%S}")
        self.selected_path = file
        self.path.setText(file.name)
        self.path.setToolTip(str(file))
        self.settings.setValue("flash/last_directory", str(file.parent))
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status.setText("已选中固件，点击「烧录」开始。")
        self._buttons()
        return True

    def _drop_path(self, event):
        if self.busy:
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

    def _show_steps(self, failed=False):
        for index, (step, name) in enumerate(zip(self.steps, self.step_names)):
            marker = "✓" if index < self.stage else "×" if index == self.stage and failed else "▶" if index == self.stage else "○"
            step.setText(f"{marker}   {name}")

    def _elapsed(self):
        if self.started is not None:
            self.elapsed.setText(f"耗时 {monotonic() - self.started:.1f} s")

    def begin(self):
        self.started = monotonic()
        self.elapsed_timer.start()
        self.log.clear()
        self.busy = True
        self.stage = -1
        self._show_steps()
        self.progress_update("正在准备烧录…", None)
        self._buttons()

    def progress_update(self, message, percent):
        self.status.setText(message)
        for index, label in reversed(tuple(enumerate(self.step_names))):
            if label in message:
                self.stage = max(self.stage, index)
                self._show_steps()
                break
        self.log.appendPlainText(f"{datetime.now():%H:%M:%S}  {message}")
        self.progress.setRange(0, 0 if percent is None else 100)
        if percent is not None:
            self.progress.setValue(percent)

    def finish(self, success, message):
        self.busy = False
        self.progress_update(message, 100 if success else max(0, self.progress.value()))
        if success:
            self.stage = len(self.steps)
        self._show_steps(failed=not success)
        self.elapsed_timer.stop()
        self._elapsed()
        if self.started is not None and self.log_directory is not None:
            try:
                self.log_directory.mkdir(parents=True, exist_ok=True)
                path = self.log_directory / f"flash-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
                path.write_text(self.log.toPlainText() + "\n" + self.elapsed.text() + "\n", encoding="utf-8")
            except OSError as error:
                self.log.appendPlainText(f"保存日志失败 · {error}")
        self.started = None
        self._buttons()
