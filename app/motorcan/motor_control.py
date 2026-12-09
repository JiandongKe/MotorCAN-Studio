"""波形页电机控制及枚举设置界面。"""
from itertools import count

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QPushButton, QRadioButton, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from .motor_command import MotorCommand
from .motor_options import CATEGORIES, DEFAULT_OPTIONS, MotorOption, load_options, save_options
from .theme import FramedCheckBox
from .wire import DLC, MOTOR_CONTROL_ID


class MotorOptionTable(QWidget):
    def __init__(self, category, options):
        super().__init__()
        self.category = category
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(("枚举数值", "显示名称", "启用"))
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.currentCellChanged.connect(self._controls)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        for name, label, action in (
            ("add", "新增", self._add), ("remove", "删除", self._remove),
            ("up", "上移", lambda: self._move(-1)), ("down", "下移", lambda: self._move(1)),
            ("restore", "恢复默认", lambda: self._fill(DEFAULT_OPTIONS[self.category])),
        ):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            actions.addWidget(button)
            setattr(self, name, button)
        actions.addStretch()
        layout.addLayout(actions)
        self._fill(options)

    def _fill(self, options):
        self.table.setRowCount(0)
        for option in options:
            self._append(option)
        if self.table.rowCount():
            self.table.setCurrentCell(0, 0)
        self._controls()

    def _append(self, option):
        row = self.table.rowCount()
        self.table.insertRow(row)
        number = QTableWidgetItem(str(option.value))
        name = QTableWidgetItem(option.name)
        enabled = QTableWidgetItem()
        enabled.setCheckState(Qt.CheckState.Checked if option.enabled else Qt.CheckState.Unchecked)
        enabled.setFlags(enabled.flags() & ~Qt.ItemFlag.ItemIsEditable)
        if self.category == "request" and option.value == 0:
            # STOP 的数值和启用状态由协议固定，只允许修改显示名称和位置。
            number.setFlags(number.flags() & ~Qt.ItemFlag.ItemIsEditable)
            enabled.setFlags(enabled.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        for column, item in enumerate((number, name, enabled)):
            self.table.setItem(row, column, item)

    def _controls(self, *_):
        row = self.table.currentRow()
        selected = self.table.item(row, 0) if row >= 0 else None
        self.remove.setEnabled(selected is not None and bool(selected.flags() & Qt.ItemFlag.ItemIsEditable))
        self.up.setEnabled(row > 0)
        self.down.setEnabled(0 <= row < self.table.rowCount() - 1)

    def _value(self, row):
        text = self.table.item(row, 0).text().strip()
        return int(text) if text.isdecimal() and len(text) <= 3 else text

    def _add(self):
        used = {self._value(row) for row in range(self.table.rowCount())}
        value = next((value for value in range(256) if value not in used), None)
        if value is None:
            QMessageBox.warning(self, "无法新增", "0～255 的枚举数值已用完")
            return
        self._append(MotorOption(value, f"选项 {value}"))
        row = self.table.rowCount() - 1
        self.table.setCurrentCell(row, 1)
        self.table.editItem(self.table.item(row, 1))

    def _remove(self):
        if self.remove.isEnabled():
            self.table.removeRow(self.table.currentRow())
            self._controls()

    def _move(self, offset):
        row = self.table.currentRow()
        destination = row + offset
        if row < 0 or not 0 <= destination < self.table.rowCount():
            return
        for column in range(self.table.columnCount()):
            first = self.table.takeItem(row, column)
            second = self.table.takeItem(destination, column)
            self.table.setItem(row, column, second)
            self.table.setItem(destination, column, first)
        self.table.setCurrentCell(destination, 0)

    def entries(self):
        return [{"value": self._value(row), "name": self.table.item(row, 1).text(),
                 "enabled": self.table.item(row, 2).checkState() == Qt.CheckState.Checked}
                for row in range(self.table.rowCount())]


class MotorOptionsDialog(QDialog):
    def __init__(self, path, options, parent):
        super().__init__(parent)
        self.path = path
        self.setWindowTitle("电机控制设置")
        self.resize(560, 370)
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        self.tables = {}
        for key, name in CATEGORIES.items():
            tab = MotorOptionTable(key, options[key])
            self.tables[key] = tab
            tabs.addTab(tab, name)
        layout.addWidget(tabs)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        try:
            self.options = save_options(self.path, {key: table.entries() for key, table in self.tables.items()})
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "保存电机控制设置失败", str(error))
            return
        super().accept()


class MotorControlPanel(QGroupBox):
    requested = Signal(int, object, bool)
    status_message = Signal(str)

    def __init__(self):
        super().__init__(objectName="motorControl")
        self.config_path = None
        self.options = DEFAULT_OPTIONS
        self.tokens = count(1)
        self.pending = None
        self.stopping = False
        self.available = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(3)
        header = QHBoxLayout()
        header.addWidget(QLabel("电机控制", objectName="motorHeading"), 1)
        self.settings_button = QPushButton("设置")
        self.settings_button.clicked.connect(self._settings)
        header.addWidget(self.settings_button)
        layout.addLayout(header)
        layout.addWidget(QLabel(f"CAN ID：0x{MOTOR_CONTROL_ID:03X} · 标准帧 · {DLC} Bytes",
                                objectName="muted", wordWrap=True))

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setSpacing(4)
        form.setVerticalSpacing(2)
        self.choices = {}
        for key, name in CATEGORIES.items():
            combo = QComboBox()
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
            self.choices[key] = combo
            form.addRow(name, combo)
        self.speed = QSpinBox(suffix=" rpm")
        self.speed.setRange(0, 65535)
        form.addRow("给定转速", self.speed)
        directions = QHBoxLayout()
        self.forward = QRadioButton("正转", checked=True)
        self.reverse = QRadioButton("反转")
        directions.addWidget(self.forward)
        directions.addWidget(self.reverse)
        directions.addStretch()
        form.addRow("旋转方向", directions)
        self.clear_fault = FramedCheckBox("清除故障", toolTip="仅 STOP 请求可清除故障")
        form.addRow(self.clear_fault)
        layout.addLayout(form)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.send_button = QPushButton("发送指令", objectName="motorSend")
        self.stop_button = QPushButton("立即停机", objectName="motorStop")
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.send_button.setFixedHeight(32)
        self.stop_button.setFixedHeight(32)
        actions.addWidget(self.send_button, 1)
        actions.addWidget(self.stop_button, 1)
        layout.addLayout(actions)
        self.send_button.clicked.connect(self._send)
        self.stop_button.clicked.connect(self._stop)
        self.choices["request"].currentIndexChanged.connect(self._controls)
        self._fill_choices()

    def load(self, path):
        self.config_path = path
        try:
            self.options = load_options(path)
        except (ValueError, OSError) as error:
            self.status_message.emit(f"电机控制设置加载失败，已使用默认选项：{error}")
        self._fill_choices()

    def _fill_choices(self):
        for key, combo in self.choices.items():
            selected = 0 if key == "request" else combo.currentData()
            combo.clear()
            for option in self.options[key]:
                if option.enabled:
                    combo.addItem(option.name, option.value)
            target = combo.findData(0 if selected is None else selected)
            combo.setCurrentIndex(target if target >= 0 else (0 if combo.count() else -1))
        self._controls()

    def _settings(self):
        if self.config_path is None:
            return
        dialog = MotorOptionsDialog(self.config_path, self.options, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.options = dialog.options
            self._fill_choices()

    def connection(self, available):
        self.available = available
        if not available:
            self.pending = None
            self.stopping = False
        self._controls()

    def _controls(self, *_):
        is_stop = self.choices["request"].currentData() == 0
        if not is_stop:
            self.clear_fault.setChecked(False)
        self.clear_fault.setEnabled(is_stop and self.pending is None)
        self.send_button.setEnabled(self.available and self.pending is None)
        self.stop_button.setEnabled(self.available and not self.stopping)

    def _send(self):
        if not self.send_button.isEnabled():
            return
        values = {key: combo.currentData() for key, combo in self.choices.items()}
        if None in values.values() or not self.speed.hasAcceptableInput():
            self.status_message.emit("请选择有效的电机控制选项并填写 0～65535 rpm 的给定转速")
            return
        self.speed.interpretText()
        self._submit(MotorCommand(**values, speed=self.speed.value(), direction=int(self.reverse.isChecked()),
                                  clear_fault=self.clear_fault.isChecked()))

    def _stop(self):
        if not self.stop_button.isEnabled():
            return
        self._submit(MotorCommand(direction=int(self.reverse.isChecked()),
                                  angle_source=self.choices["angle_source"].currentData() or 0,
                                  sensor=self.choices["sensor"].currentData() or 0), immediate=True)

    def _submit(self, command, immediate=False):
        self.pending = next(self.tokens)
        self.stopping = immediate
        self._controls()
        self.requested.emit(self.pending, command, immediate)

    def finished(self, token, success):
        if self.pending == token:
            self.pending = None
            if success and not self.stopping:
                self.clear_fault.setChecked(False)
            self.stopping = False
            self._controls()
